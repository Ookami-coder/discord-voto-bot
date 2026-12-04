import os
import math
import asyncio
from datetime import datetime, timezone, timedelta
import discord
from discord import app_commands
from discord.ext import commands, tasks
import psycopg2
from psycopg2.extras import RealDictCursor
import nest_asyncio
from fastapi import FastAPI
import uvicorn
import httpx

nest_asyncio.apply()

# --- CONFIGURACION INICIAL ---
TOKEN = os.getenv("DISCORD_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)
app = FastAPI()

# --- GESTION DE BASE DE DATOS (SUPABASE / POSTGRESQL) ---
def ejecutar_query(query, params=None, fetch=False, commit=False):
    if not DATABASE_URL:
        print("Error: DATABASE_URL no esta configurada.")
        return None
    conn = None
    try:
        conn = psycopg2.connect(DATABASE_URL)
        with conn.cursor() as cur:
            cur.execute(query, params)
            result = cur.fetchall() if fetch else None
            if commit:
                conn.commit()
            return result
    except Exception as e:
        print(f"Error en base de datos: {e}")
        return None
    finally:
        if conn:
            conn.close()

def inicializar_db():
    query = """
    CREATE TABLE IF NOT EXISTS muteos (
        usuario_id BIGINT NOT NULL,
        servidor_id BIGINT NOT NULL,
        expira_en TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (usuario_id, servidor_id)
    );
    """
    ejecutar_query(query, commit=True)
    print("Base de datos verificada e inicializada correctamente.")

# --- TAREA EN SEGUNDO PLANO: DESMUTEO AUTOMATICO ---
@tasks.loop(seconds=10)
async def verificar_muteos_expirados():
    ahora = datetime.now(timezone.utc)
    query_select = "SELECT usuario_id, servidor_id FROM muteos WHERE expira_en <= %s"
    expirados = await asyncio.to_thread(ejecutar_query, query_select, (ahora,), fetch=True)

    if expirados:
        for row in expirados:
            usuario_id, servidor_id = row
            guild = bot.get_guild(servidor_id)
            if guild:
                miembro = guild.get_member(usuario_id)
                if miembro and miembro.voice and miembro.voice.channel:
                    try:
                        await miembro.edit(mute=False)
                        print(f"Usuario {miembro.name} desmuteado automaticamente.")
                    except Exception as e:
                        print(f"No se pudo desmutear a {usuario_id}: {e}")

            query_delete = "DELETE FROM muteos WHERE usuario_id = %s AND servidor_id = %s"
            await asyncio.to_thread(ejecutar_query, query_delete, (usuario_id, servidor_id), commit=True)

# --- COMPONENTES DE INTERFAZ: ACCESO A CANAL PRIVADO ---
class VotoAccesoControl(discord.ui.View):
    def __init__(self, miembro_solicitante, canal_privado, votantes_requeridos, mensaje_ctx=None):
        super().__init__(timeout=60.0)
        self.miembro_solicitante = miembro_solicitante
        self.canal_privado = canal_privado
        self.votantes_requeridos = votantes_requeridos
        self.mensaje_ctx = mensaje_ctx
        self.votos_favor = set()

    @discord.ui.button(label="Permitir", style=discord.ButtonStyle.success)
    async def permitir(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.voice or interaction.user.voice.channel != self.canal_privado:
            await interaction.response.send_message("Debes estar dentro de la llamada privada para aprobar.", ephemeral=True)
            return

        if interaction.user.id in self.votos_favor:
            await interaction.response.send_message("Ya has votado a favor.", ephemeral=True)
            return

        self.votos_favor.add(interaction.user.id)
        votos_actuales = len(self.votos_favor)

        if votos_actuales >= self.votantes_requeridos:
            self.stop()
            try:
                await self.canal_privado.set_permissions(self.miembro_solicitante, connect=True)
                if self.miembro_solicitante.voice and self.miembro_solicitante.voice.channel:
                    await self.miembro_solicitante.move_to(self.canal_privado)
                    await interaction.response.edit_message(content=f"Votacion Aprobada! Moviendo a {self.miembro_solicitante.mention} a {self.canal_privado.mention}.", view=None)
                else:
                    await interaction.response.edit_message(content=f"Votacion Aprobada! {self.miembro_solicitante.mention} ya tiene permiso para entrar a {self.canal_privado.mention} (conectate manualmente).", view=None)
            except discord.Forbidden:
                await interaction.response.edit_message(content="Votacion aprobada, pero **no tengo permisos** para editar el canal o mover miembros.", view=None)
            except Exception as e:
                await interaction.response.edit_message(content=f"Error al otorgar acceso: {e}", view=None)
        else:
            await interaction.response.edit_message(content=f"Solicitud de entrada de {self.miembro_solicitante.mention} a {self.canal_privado.mention}.\nVotos a favor: {votos_actuales}/{self.votantes_requeridos}")

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.mensaje_ctx:
            try:
                await self.mensaje_ctx.edit(content=f"Solicitud de entrada de {self.miembro_solicitante.name} expirada.", view=self)
            except Exception as e:
                print(f"Error al editar timeout solicitud: {e}")

# --- COMPONENTES DE INTERFAZ: VOTACION SI VS NO (SACAR / MOVER / MUTEAR) ---
class VotoControl(discord.ui.View):
    def __init__(self, miembro_objetivo, total_elegibles, accion, tiempo_minutos=None, canal_destino=None, mensaje_ctx=None):
        super().__init__(timeout=60.0)
        self.miembro_objetivo = miembro_objetivo
        self.total_elegibles = total_elegibles
        self.accion = accion
        self.tiempo_minutos = tiempo_minutos
        self.canal_destino = canal_destino
        self.mensaje_ctx = mensaje_ctx
        self.votos_si = set()
        self.votos_no = set()
        self.finalizada = False

    def _texto_estado(self):
        detalles = f" por {self.tiempo_minutos} minutos" if self.tiempo_minutos else ""
        if self.canal_destino:
            detalles = f" a {self.canal_destino.mention}"
        return (
            f"Votacion para **{self.accion}** a {self.miembro_objetivo.mention}{detalles}.\n"
            f"A favor: **{len(self.votos_si)}** | En contra: **{len(self.votos_no)}** *(Tienes 1 minuto; gana la mayoria que vote)*"
        )

    async def _ejecutar_sancion(self, guild):
        detalles = f" por {self.tiempo_minutos} minutos" if self.tiempo_minutos else ""
        if self.canal_destino:
            detalles = f" a {self.canal_destino.name}"

        if not self.miembro_objetivo.voice or not self.miembro_objetivo.voice.channel:
            return f"Votacion aprobada ({len(self.votos_si)} vs {len(self.votos_no)}), pero {self.miembro_objetivo.mention} ya salio de la llamada."

        try:
            if self.accion == "sacar":
                await self.miembro_objetivo.move_to(None)
            elif self.accion == "mover" and self.canal_destino:
                await self.miembro_objetivo.move_to(self.canal_destino)
            elif self.accion == "mutear" and self.tiempo_minutos:
                await self.miembro_objetivo.edit(mute=True)
                expiracion = datetime.now(timezone.utc) + timedelta(minutes=self.tiempo_minutos)
                query_mute = """
                    INSERT INTO muteos (usuario_id, servidor_id, expira_en) 
                    VALUES (%s, %s, %s) 
                    ON CONFLICT (usuario_id, servidor_id) 
                    DO UPDATE SET expira_en = EXCLUDED.expira_en
                """
                await asyncio.to_thread(ejecutar_query, query_mute, (self.miembro_objetivo.id, guild.id, expiracion), commit=True)

            return f"Votacion Aprobada ({len(self.votos_si)} a favor vs {len(self.votos_no)} en contra)! Se aplico **{self.accion}** a {self.miembro_objetivo.mention}{detalles}."
        except discord.Forbidden:
            return f"Votacion aprobada, pero **no tengo permisos** (o mi rol es inferior) para {self.accion} a {self.miembro_objetivo.mention}."
        except Exception as e:
            return f"Error al aplicar {self.accion}: {e}"

    async def _procesar_voto(self, interaction: discord.Interaction, a_favor: bool):
        if self.finalizada:
            await interaction.response.send_message("Esta votacion ya finalizo.", ephemeral=True)
            return

        if not self.miembro_objetivo.voice or not self.miembro_objetivo.voice.channel:
            self.finalizada = True
            self.stop()
            await interaction.response.edit_message(content="El usuario objetivo salio de la llamada. Votacion cancelada.", view=None)
            return

        if not interaction.user.voice or interaction.user.voice.channel != self.miembro_objetivo.voice.channel:
            await interaction.response.send_message("Debes estar en la misma llamada para votar.", ephemeral=True)
            return

        uid = interaction.user.id
        if a_favor:
            self.votos_no.discard(uid)
            self.votos_si.add(uid)
        else:
            self.votos_si.discard(uid)
            self.votos_no.add(uid)

        mayoria_absoluta = (self.total_elegibles // 2) + 1

        if len(self.votos_si) >= mayoria_absoluta:
            self.finalizada = True
            self.stop()
            resultado_texto = await self._ejecutar_sancion(interaction.guild)
            await interaction.response.edit_message(content=resultado_texto, view=None)

