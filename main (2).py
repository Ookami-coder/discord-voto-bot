import discord
from discord import app_commands
from discord.ext import commands, tasks
import asyncio
import psycopg2
from datetime import datetime, timedelta, timezone
import os
import nest_asyncio
from fastapi import FastAPI
import uvicorn
from httpx import AsyncClient

# Permitir bucles anidados en entornos asincronos
nest_asyncio.apply()

# Configuracion de permisos de Discord
intents = discord.Intents.default()
intents.members = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)
DB_URI = os.getenv("DATABASE_URL")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

app = FastAPI()
slash_commands_synced = False


# --- FUNCIONES AUXILIARES DE BASE DE DATOS ---
def ejecutar_query(query, params=(), fetch=False, commit=False):
    conn = psycopg2.connect(DB_URI)
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(query, params)
            resultado = cursor.fetchall() if fetch else None
            if commit:
                conn.commit()
            return resultado
        finally:
            cursor.close()
    finally:
        conn.close()


def inicializar_db():
    query = """
        CREATE TABLE IF NOT EXISTS muteos (
            usuario_id BIGINT,
            servidor_id BIGINT,
            expira_en TIMESTAMP WITH TIME ZONE,
            PRIMARY KEY (usuario_id, servidor_id)
        )
    """
    query_historial = """
        CREATE TABLE IF NOT EXISTS registro_votaciones (
            id BIGSERIAL PRIMARY KEY,
            servidor_id BIGINT NOT NULL,
            canal_id BIGINT NOT NULL,
            iniciador_id BIGINT NOT NULL,
            objetivo_id BIGINT,
            tipo TEXT NOT NULL,
            votos_si INTEGER NOT NULL,
            votos_no INTEGER NOT NULL,
            resultado TEXT NOT NULL,
            creado_en TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
    """
    ejecutar_query(query, commit=True)
    ejecutar_query(query_historial, commit=True)


# Protecciones temporales en memoria (se reinician si Render reinicia el proceso).
CANALES_CON_VOTACION_ACTIVA = set()
ULTIMAS_VOTACIONES = {}
TIEMPO_ANTIREPETICION = timedelta(minutes=5)


def clave_antirepeticion(guild_id, tipo, objetivo_id, canal_id=None):
    return (guild_id, tipo, objetivo_id, canal_id)


def comprobar_antirepeticion(guild_id, tipo, objetivo_id, canal_id=None):
    clave = clave_antirepeticion(guild_id, tipo, objetivo_id, canal_id)
    ultima = ULTIMAS_VOTACIONES.get(clave)
    ahora = datetime.now(timezone.utc)
    if ultima and ahora - ultima < TIEMPO_ANTIREPETICION:
        restante = TIEMPO_ANTIREPETICION - (ahora - ultima)
        return False, max(1, int(restante.total_seconds()))
    return True, 0


def registrar_inicio_votacion(guild_id, tipo, objetivo_id, canal_id=None):
    clave = clave_antirepeticion(guild_id, tipo, objetivo_id, canal_id)
    ULTIMAS_VOTACIONES[clave] = datetime.now(timezone.utc)


async def guardar_resultado_votacion(
    guild_id, canal_id, iniciador_id, objetivo_id, tipo, votos_si, votos_no, resultado
):
    query = """
        INSERT INTO registro_votaciones
        (servidor_id, canal_id, iniciador_id, objetivo_id, tipo,
         votos_si, votos_no, resultado)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """
    try:
        await asyncio.to_thread(
            ejecutar_query,
            query,
            (guild_id, canal_id, iniciador_id, objetivo_id, tipo,
             votos_si, votos_no, resultado),
            commit=True,
        )
    except Exception as e:
        print(f"Error guardando historial de votacion: {e}")


# --- BUCLE DE VERIFICACION DE MUTEOS EXPIRADOS ---
@tasks.loop(seconds=10)
async def verificar_muteos_expirados():
    try:
        ahora = datetime.now(timezone.utc)
        query_select = "SELECT usuario_id, servidor_id FROM muteos WHERE expira_en <= %s"
        expirados = await asyncio.to_thread(
            ejecutar_query, query_select, (ahora,), fetch=True
        )

        if expirados:
            for usuario_id, servidor_id in expirados:
                guild = bot.get_guild(servidor_id)
                if guild:
                    miembro = guild.get_member(usuario_id)
                    if miembro and miembro.voice:
                        try:
                            await miembro.edit(mute=False)
                            print(f"Desmuteado automaticamente por tiempo cumplido: {miembro.name}")
                        except Exception as e:
                            print(f"Error desmuteando a {usuario_id}: {e}")

                query_delete = """
                    DELETE FROM muteos
                    WHERE usuario_id = %s AND servidor_id = %s
                """
                await asyncio.to_thread(
                    ejecutar_query,
                    query_delete,
                    (usuario_id, servidor_id),
                    commit=True,
                )
    except Exception as e:
        print(f"Error en bucle de verificacion de muteos: {e}")


# --- VISTA REUTILIZABLE DE VOTACION SI/NO ---
class VotoSiNoView(discord.ui.View):
    def __init__(
        self,
        *,
        votantes_elegibles,
        canal_votacion,
        descripcion,
        aplicar_accion,
        iniciador_id,
        guild_id,
        tipo,
        objetivo_id=None,
        timeout=60.0,
    ):
        super().__init__(timeout=timeout)
        self.votantes_elegibles = set(votantes_elegibles)
        self.canal_votacion = canal_votacion
        self.descripcion = descripcion
        self.aplicar_accion = aplicar_accion
        self.iniciador_id = iniciador_id
        self.guild_id = guild_id
        self.tipo = tipo
        self.objetivo_id = objetivo_id
        self.votos = {}  # user_id: True (SI) / False (NO)
        self.mensaje = None
        self.finalizada = False

    def resumen_votos(self):
        si = sum(1 for voto in self.votos.values() if voto is True)
        no = sum(1 for voto in self.votos.values() if voto is False)
        pendientes = len(self.votantes_elegibles) - len(self.votos)
        return si, no, pendientes

    def contenido_actual(self):
        si, no, pendientes = self.resumen_votos()
        return (
            f"{self.descripcion}\n\n"
            f"**SÍ:** {si}  |  **NO:** {no}\n"
            f"Votos pendientes: {pendientes}\n"
            "La votacion finaliza cuando todos los votantes elegibles participen "
            "o al cumplirse 60 segundos."
        )

    async def registrar_voto(self, interaction: discord.Interaction, voto_si: bool):
        if self.finalizada:
            await interaction.response.send_message(
                "Esta votacion ya finalizo.", ephemeral=True
            )
            return

        usuario_id = interaction.user.id

        # La lista se fija al iniciar la votacion. No se admiten usuarios
        # que no estuvieran en el canal al comenzar.
        if usuario_id not in self.votantes_elegibles:
            await interaction.response.send_message(
                "No formas parte de los votantes elegibles de esta votacion.",
                ephemeral=True,
            )
            return

        # Verificar que el usuario siga en el canal correspondiente.
        voz = getattr(interaction.user, "voice", None)
        if not voz or voz.channel != self.canal_votacion:
            await interaction.response.send_message(
                "Debes seguir en el canal de voz correspondiente para votar.",
                ephemeral=True,
            )
            return

        if usuario_id in self.votos:
            await interaction.response.send_message(
                "Ya has registrado tu voto.", ephemeral=True
            )
            return

        self.votos[usuario_id] = voto_si
        si, no, pendientes = self.resumen_votos()

        # Si todos los votantes elegibles participaron, cerrar antes del timeout.
        if pendientes <= 0:
            await interaction.response.defer()
            await self.finalizar(interaction=interaction)
            return

        await interaction.response.edit_message(
            content=self.contenido_actual(), view=self
        )

    @discord.ui.button(label="SÍ", style=discord.ButtonStyle.success)
    async def votar_si(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.registrar_voto(interaction, True)

    @discord.ui.button(label="NO", style=discord.ButtonStyle.danger)
    async def votar_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.registrar_voto(interaction, False)

    async def finalizar(self, interaction=None):
        if self.finalizada:
            return

        self.finalizada = True
        self.stop()

        for child in self.children:
            child.disabled = True

        si, no, _ = self.resumen_votos()

        if si > no:
            resultado_estado = "APROBADA"
            try:
                resultado_accion = await self.aplicar_accion()
                contenido = (
                    f"**VOTACION APROBADA**\n"
                    f"{self.descripcion}\n\n"
                    f"Resultado: **SÍ {si}** | **NO {no}**\n"
                    f"Iniciada por: <@{self.iniciador_id}>\n"
                    f"{resultado_accion}"
                )
            except discord.Forbidden:
                contenido = (
                    f"**VOTACION APROBADA, PERO NO SE PUDO EJECUTAR**\n"
                    f"Resultado: **SÍ {si}** | **NO {no}**\n"
                    "El bot no tiene los permisos necesarios o su rol es inferior."
                )
            except Exception as e:
                print(f"Error al ejecutar la accion aprobada: {e}")
                contenido = (
                    f"**VOTACION APROBADA, PERO OCURRIO UN ERROR**\n"
                    f"Resultado: **SÍ {si}** | **NO {no}**\n"
                    f"Error: `{type(e).__name__}`"
                )
        else:
            resultado_estado = "RECHAZADA"
            contenido = (
                f"**VOTACION RECHAZADA**\n"
                f"{self.descripcion}\n\n"
                f"Resultado: **SÍ {si}** | **NO {no}**\n"
                f"Iniciada por: <@{self.iniciador_id}>\n"
                "Hubo empate, mas votos NO o ningun voto."
            )

        try:
            await guardar_resultado_votacion(
                self.guild_id,
                self.canal_votacion.id,
                self.iniciador_id,
                self.objetivo_id,
                self.tipo,
                si,
                no,
                resultado_estado,
            )
            print(
                f"Votacion {resultado_estado}: tipo={self.tipo}, "
                f"iniciador={self.iniciador_id}, objetivo={self.objetivo_id}, "
                f"SI={si}, NO={no}, canal={self.canal_votacion.id}"
            )
        finally:
            CANALES_CON_VOTACION_ACTIVA.discard(self.canal_votacion.id)

        try:
            if interaction is not None:
                await interaction.edit_original_response(
                    content=contenido, view=self
                )
            elif self.mensaje is not None:
                await self.mensaje.edit(content=contenido, view=self)
        except Exception as e:
            print(f"Error actualizando el resultado de la votacion: {e}")

    async def on_timeout(self):
        await self.finalizar()


# --- FUNCION CENTRAL PARA INICIAR VOTACIONES ---
async def iniciar_votacion(
    interaction: discord.Interaction,
    *,
    canal_votacion,
    votantes_elegibles,
    descripcion,
    aplicar_accion,
    tipo,
    objetivo_id=None,
    clave_objetivo_id=None,
):
    canal_id = canal_votacion.id

    if canal_id in CANALES_CON_VOTACION_ACTIVA:
        await interaction.response.send_message(
            "Ya hay una votacion activa en ese canal. Espera a que termine.",
            ephemeral=True,
        )
        return False

    # Conservamos los miembros elegibles para poder mencionarlos de forma segura.
    miembros_votantes = [
        m for m in votantes_elegibles
        if not m.bot and m.id != interaction.user.id
    ]
    votantes = {m.id for m in miembros_votantes}
    if not votantes:
        await interaction.response.send_message(
            "No hay votantes elegibles aparte de quien inicio la votacion. "
            "No se puede iniciar.",
            ephemeral=True,
        )
        return False

    CANALES_CON_VOTACION_ACTIVA.add(canal_id)
    view = VotoSiNoView(
        votantes_elegibles=votantes,
        canal_votacion=canal_votacion,
        descripcion=f"**Iniciada por:** {interaction.user.mention}\n{descripcion}",
        aplicar_accion=aplicar_accion,
        iniciador_id=interaction.user.id,
        guild_id=interaction.guild.id,
        tipo=tipo,
        objetivo_id=objetivo_id,
    )
    try:
        # Notifica solo a quienes pueden votar. Se desactivan @everyone y roles.
        menciones = " ".join(m.mention for m in miembros_votantes)
        aviso = (
            "🔔 **¡Votación abierta!** Se ha mencionado a los miembros elegibles "
            "para que puedan participar.\n"
            f"{menciones}\n\n"
        )
        await interaction.response.send_message(
            aviso + view.contenido_actual(),
            view=view,
            allowed_mentions=discord.AllowedMentions(
                users=miembros_votantes,
                roles=False,
                everyone=False,
            ),
        )
        view.mensaje = await interaction.original_response()
        clave_tipo = "moderacion" if tipo in {"sacar", "mover", "mutear", "desmutear"} else tipo
        registrar_inicio_votacion(
            interaction.guild.id,
            clave_tipo,
            clave_objetivo_id if clave_objetivo_id is not None else objetivo_id,
            canal_id if tipo == "solicitar" else None,
        )
        return True
    except Exception:
        CANALES_CON_VOTACION_ACTIVA.discard(canal_id)
        raise


# --- COMANDOS SLASH: /VOTO ---
voto = app_commands.Group(
    name="voto",
    description="Inicia votaciones de moderacion en un canal de voz.",
)


async def preparar_voto_moderacion(
    interaction: discord.Interaction,
    miembro: discord.Member,
    accion: str,
    *,
    canal_destino: discord.VoiceChannel = None,
    minutos: int = None,
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Este comando solo puede utilizarse dentro de un servidor.",
            ephemeral=True,
        )
        return

    if interaction.user.id == miembro.id:
        await interaction.response.send_message(
            "No puedes iniciar una votacion contra ti mismo.", ephemeral=True
        )
        return

    if not miembro.voice or not miembro.voice.channel:
        await interaction.response.send_message(
            "El usuario objetivo debe estar conectado a un canal de voz.",
            ephemeral=True,
        )
        return

    permitido, espera = comprobar_antirepeticion(
        interaction.guild.id, "moderacion", miembro.id
    )
    if not permitido:
        await interaction.response.send_message(
            f"Ya se inicio recientemente una votacion contra ese usuario. "
            f"Espera {espera} segundos antes de repetirla.", ephemeral=True
        )
        return

    canal_origen = miembro.voice.channel

    if accion == "mover":
        if canal_destino is None:
            await interaction.response.send_message(
                "Debes seleccionar un canal de destino.", ephemeral=True
            )
            return
        if canal_destino == canal_origen:
            await interaction.response.send_message(
                "El usuario ya esta en ese canal.", ephemeral=True
            )
            return

    if accion == "mutear":
        if miembro.voice.self_mute or miembro.voice.mute:
            # El mute de servidor puede ser ya una sancion; evitamos duplicar.
            query = """
                SELECT expira_en FROM muteos
                WHERE usuario_id = %s AND servidor_id = %s
            """
            existente = await asyncio.to_thread(
                ejecutar_query,
                query,
                (miembro.id, interaction.guild.id),
                fetch=True,
            )
            if existente:
                await interaction.response.send_message(
                    "Ese usuario ya tiene un muteo temporal registrado.",
                    ephemeral=True,
                )
                return

    if accion == "desmutear":
        query = """
            SELECT expira_en FROM muteos
            WHERE usuario_id = %s AND servidor_id = %s
        """
        existente = await asyncio.to_thread(
            ejecutar_query,
            query,
            (miembro.id, interaction.guild.id),
            fetch=True,
        )
        if not miembro.voice.mute and not existente:
            await interaction.response.send_message(
                "Ese usuario no tiene un muteo de servidor ni un muteo temporal registrado.",
                ephemeral=True,
            )
            return

    # La persona objetivo queda excluida. Los bots tampoco pueden votar.
    votantes = [
        m for m in canal_origen.members
        if not m.bot
        and m.id != miembro.id
        and m.id != interaction.user.id
    ]

    if accion == "sacar":
        descripcion = f"¿Desean sacar a {miembro.mention} del canal {canal_origen.mention}?"

        async def aplicar():
            await miembro.move_to(None)
            return f"{miembro.mention} fue desconectado del canal de voz."

    elif accion == "mover":
        descripcion = (
            f"¿Desean mover a {miembro.mention} de {canal_origen.mention} "
            f"a {canal_destino.mention}?"
        )

        async def aplicar():
            await miembro.move_to(canal_destino)
            return f"{miembro.mention} fue movido a {canal_destino.mention}."

    elif accion == "mutear":
        minutos = minutos or 5
        descripcion = (
            f"¿Desean mutear a {miembro.mention} durante **{minutos} minutos**?"
        )

        async def aplicar():
            await miembro.edit(mute=True)
            expiracion = datetime.now(timezone.utc) + timedelta(minutes=minutos)
            query_mute = """
                INSERT INTO muteos (usuario_id, servidor_id, expira_en)
                VALUES (%s, %s, %s)
                ON CONFLICT (usuario_id, servidor_id)
                DO UPDATE SET expira_en = EXCLUDED.expira_en
            """
            await asyncio.to_thread(
                ejecutar_query,
                query_mute,
                (miembro.id, interaction.guild.id, expiracion),
                commit=True,
            )
            return f"{miembro.mention} fue muteado durante {minutos} minutos."

    elif accion == "desmutear":
        descripcion = f"¿Desean quitar el muteo de {miembro.mention}?"

        async def aplicar():
            if miembro.voice and miembro.voice.mute:
                await miembro.edit(mute=False)

            query_delete = """
                DELETE FROM muteos
                WHERE usuario_id = %s AND servidor_id = %s
            """
            await asyncio.to_thread(
                ejecutar_query,
                query_delete,
                (miembro.id, interaction.guild.id),
                commit=True,
            )
            return f"Se quito el muteo de {miembro.mention}."

    else:
        await interaction.response.send_message(
            "Accion no valida.", ephemeral=True
        )
        return

    await iniciar_votacion(
        interaction,
        canal_votacion=canal_origen,
        votantes_elegibles=votantes,
        descripcion=descripcion,
        aplicar_accion=aplicar,
        tipo=accion,
        objetivo_id=miembro.id,
        clave_objetivo_id=miembro.id,
    )


@voto.command(name="sacar", description="Votar para sacar a alguien de su canal de voz.")
@app_commands.describe(usuario="Miembro que se desea sacar.")
async def voto_sacar(interaction: discord.Interaction, usuario: discord.Member):
    await preparar_voto_moderacion(interaction, usuario, "sacar")


@voto.command(name="mover", description="Votar para mover a alguien a otro canal de voz.")
@app_commands.describe(
    usuario="Miembro que se desea mover.",
    canal="Canal de voz al que se desea mover.",
)
async def voto_mover(
    interaction: discord.Interaction,
    usuario: discord.Member,
    canal: discord.VoiceChannel,
):
    await preparar_voto_moderacion(
        interaction, usuario, "mover", canal_destino=canal
    )


@voto.command(name="mutear", description="Votar para mutear temporalmente a alguien.")
@app_commands.describe(
    usuario="Miembro que se desea mutear.",
    minutos="Duracion del muteo en minutos (por defecto: 5).",
)
async def voto_mutear(
    interaction: discord.Interaction,
    usuario: discord.Member,
    minutos: app_commands.Range[int, 1, 1440] = 5,
):
    await preparar_voto_moderacion(
        interaction, usuario, "mutear", minutos=minutos
    )


@voto.command(name="desmutear", description="Votar para quitar el muteo de alguien.")
@app_commands.describe(usuario="Miembro al que se desea quitar el muteo.")
async def voto_desmutear(interaction: discord.Interaction, usuario: discord.Member):
    await preparar_voto_moderacion(interaction, usuario, "desmutear")


bot.tree.add_command(voto)


# --- COMANDO SLASH: /SOLICITAR ---
@bot.tree.command(
    name="solicitar",
    description="Solicita permiso para entrar a un canal de voz privado.",
)
@app_commands.describe(canal="Canal de voz privado al que deseas entrar.")
async def solicitar_acceso(
    interaction: discord.Interaction,
    canal: discord.VoiceChannel,
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Este comando solo puede utilizarse dentro de un servidor.",
            ephemeral=True,
        )
        return

    if interaction.user.voice and interaction.user.voice.channel == canal:
        await interaction.response.send_message(
            "Ya estas conectado a ese canal.", ephemeral=True
        )
        return

    permitido, espera = comprobar_antirepeticion(
        interaction.guild.id, "solicitar", interaction.user.id, canal.id
    )
    if not permitido:
        await interaction.response.send_message(
            f"Ya solicitaste acceso a ese canal recientemente. "
            f"Espera {espera} segundos antes de repetir la solicitud.",
            ephemeral=True,
        )
        return

    # El solicitante es el iniciador y no vota su propia solicitud.
    votantes = [
        m for m in canal.members
        if not m.bot and m.id != interaction.user.id
    ]

    descripcion = (
        f"{interaction.user.mention} solicita entrar a {canal.mention}.\n"
        "¿Permiten que entre?"
    )

    async def aplicar():
        await canal.set_permissions(interaction.user, connect=True)
        if interaction.user.voice and interaction.user.voice.channel:
            await interaction.user.move_to(canal)
            return (
                f"Se concedio acceso y {interaction.user.mention} fue movido "
                f"a {canal.mention}."
            )
        return (
            f"Se concedio permiso a {interaction.user.mention} para entrar "
            f"a {canal.mention}."
        )

    await iniciar_votacion(
        interaction,
        canal_votacion=canal,
        votantes_elegibles=votantes,
        descripcion=descripcion,
        aplicar_accion=aplicar,
        tipo="solicitar",
        objetivo_id=interaction.user.id,
        clave_objetivo_id=interaction.user.id,
    )


# --- EVENTOS DEL BOT ---
@bot.event
async def on_ready():
    global slash_commands_synced

    print(f"Bot Online en la nube como {bot.user}")

    try:
        await asyncio.to_thread(inicializar_db)

        if not verificar_muteos_expirados.is_running():
            verificar_muteos_expirados.start()

        if not mantener_bot_vivo.is_running() and RENDER_EXTERNAL_URL:
            mantener_bot_vivo.start()

        if not slash_commands_synced:
            comandos = await bot.tree.sync()
            slash_commands_synced = True
            print(f"Comandos slash sincronizados: {len(comandos)}")
    except Exception as e:
        print(f"Error inicializando componentes en on_ready: {e}")


@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot:
        return

    if after.channel and not before.channel:
        query = """
            SELECT expira_en FROM muteos
            WHERE usuario_id = %s AND servidor_id = %s
        """
        resultado = await asyncio.to_thread(
            ejecutar_query,
            query,
            (member.id, member.guild.id),
            fetch=True,
        )

        if resultado:
            fecha_expiracion = resultado[0][0]
            ahora = datetime.now(timezone.utc)

            if fecha_expiracion > ahora:
                try:
                    await member.edit(mute=True)
                    print(f"Muteo re-aplicado automaticamente a {member.name}.")
                except Exception as e:
                    print(f"No se pudo re-mutear al usuario: {e}")


# --- RUTAS DE FASTAPI (REQUERIDO POR RENDER) ---
@app.get("/")
async def root():
    return {"status": "online", "message": "Bot is running 24/7 with FastAPI"}


@app.on_event("startup")
async def startup_event():
    token = os.getenv("DISCORD_TOKEN")
    if token:
        asyncio.create_task(bot.start(token))
        print("Bot de Discord lanzado exitosamente en segundo plano asincrono.")
    else:
        print("Error critico: No se encontro la variable de entorno DISCORD_TOKEN.")


# --- SISTEMA KEEP ALIVE ---
@tasks.loop(minutes=10)
async def mantener_bot_vivo():
    if not RENDER_EXTERNAL_URL:
        print("Advertencia: RENDER_EXTERNAL_URL no configurada. El bot podria dormirse.")
        return

    try:
        async with AsyncClient() as client:
            response = await client.get(RENDER_EXTERNAL_URL)
            if response.status_code == 200:
                print("Keep-Alive exitoso: Senal enviada correctamente a FastAPI.")
    except Exception as e:
        print(f"Error en el bucle de auto-ping: {e}")


# --- ARRANQUE PRINCIPAL DEL SERVIDOR WEB ---
if __name__ == "__main__":
    try:
        inicializar_db()
        print("Base de datos verificada e inicializada correctamente.")
    except Exception as e:
        print(f"Error inicializando la base de datos: {e}")

    puerto = int(os.getenv("PORT", 10000))
    print(f"Iniciando Uvicorn en el puerto {puerto}...")
    uvicorn.run(app, host="0.0.0.0", port=puerto, reload=False)
