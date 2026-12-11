"""
Portal "Mis Cobros" — Streamlit
--------------------------------------------------------------
- Bloqueo por IP pública del navegador (misma lógica que el Portal de Capacitación).
- Login por operador con contraseña individual en secrets.toml.
- Cada operador ve SOLO sus cobros (leídos del Google Sheet del form).
- Editar = reenviar el Google Form prellenado con el mismo operador y
  oportunidad; el Apps Script de deduplicación sobrescribe la fila.
- Vista administrador: ve todos los operadores y puede eliminar registros.
"""
import hmac
import html
import ipaddress
import json
import re
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

# ==========================================
# CONFIGURACIÓN
# ==========================================
st.set_page_config(page_title="Mis Cobros", page_icon="💶", layout="wide")

TZ = ZoneInfo("America/Bogota")
TODOS = "(Todos los operadores)"
MAX_INTENTOS = 5

# Encabezados EXACTOS de la hoja de respuestas (se buscan por nombre, no por letra)
# Opcionales: si la hoja aún no las tiene, la app funciona igual (quedan vacías)
COLUMNAS_OPCIONALES = {
    "fecha_cobro": "Fecha del cobro",   # Pregunta tipo Fecha del formulario (día en que se cobró)
    "fecha_registro": "Fecha de registro",  # La escribe el Apps Script: primer registro, no cambia al editar
}

COLUMNAS = {
    "fecha": "Marca temporal",
    "operador": "Operador",
    "oportunidad": "Id Oportunidad",
    "llamada": "ID de la llamada",
    "importe": "Importe cobrado",
    "tipo": "Tipos de deuda",
}


def ahora_col() -> datetime:
    return datetime.now(TZ)


def normalizar(txt) -> str:
    """Compara nombres sin importar mayúsculas ni espacios de más."""
    return " ".join(str(txt or "").split()).casefold()


# ==========================================
# VALIDACIÓN DE IP PÚBLICA (igual que el otro portal, sin streamlit_javascript)
# ==========================================
CAMPO_IP = "ip_publica_navegador"  # campo de texto oculto por donde el navegador entrega su IP pública
CSS_CAMPO_IP = f"""
<style>
.st-key-{CAMPO_IP},
div[data-testid="stTextInput"]:has(input[aria-label="{CAMPO_IP}"]) {{
  position: absolute !important; left: -10000px !important; width: 1px; height: 1px; overflow: hidden;
}}
</style>
"""


def validar_ip(ip_usuario: str) -> bool:
    if not ip_usuario or not isinstance(ip_usuario, str):
        return False
    rangos = st.secrets.get("network", {}).get("ips_permitidas", ["127.0.0.1"])
    try:
        ip_obj = ipaddress.ip_address(ip_usuario.strip())
        return any(ip_obj in ipaddress.ip_network(r, strict=False) for r in rangos)
    except ValueError:
        return False


def detectar_ip_publica():
    """
    El NAVEGADOR consulta su IP pública en ipify (como antes) y la escribe en el campo oculto CAMPO_IP:
    llega a Python como el valor de un st.text_input normal (sin cookies ni recargas).
    Usa components.html (el mismo tipo de iframe del formulario), no el componente streamlit_javascript,
    que en algunas redes no cargaba ("No se pudo obtener el módulo importado dinámicamente").
    """
    components.html(
        f"""
<script>
(async () => {{
  const app = window.parent;               // documento de la app (mismo origen)
  let ip = "";
  try {{
    const r = await fetch("https://api.ipify.org?format=json", {{cache: "no-store"}});
    ip = (await r.json()).ip || "";
  }} catch (e) {{}}
  ip = ip || "ERROR";
  for (let i = 0; i < 100; i++) {{
    const campo = app.document.querySelector('input[aria-label="{CAMPO_IP}"]');
    if (campo) {{
      const setter = Object.getOwnPropertyDescriptor(app.HTMLInputElement.prototype, "value").set;
      campo.focus();
      setter.call(campo, ip);
      campo.dispatchEvent(new app.Event("input", {{bubbles: true}}));
      campo.dispatchEvent(new app.KeyboardEvent("keydown", {{key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}}));
      campo.blur();
      return;
    }}
    await new Promise(r => setTimeout(r, 100));
  }}
}})();
</script>
""",
        height=0,
    )


# ==========================================
# LECTURA DEL GOOGLE SHEET (vía Apps Script Web App + token)
# ==========================================

def parsear_importe(valor):
    """'12,29€' -> 12.29 | '1.234,56' -> 1234.56 | '12.29' -> 12.29 | '' -> None"""
    txt = re.sub(r"[^0-9,.]", "", str(valor or ""))
    num = re.sub(r"[^0-9]", "", txt)
    if not num:
        return None
    m = re.search(r"[.,](\d{1,2})$", txt)
    dec = len(m.group(1)) if m else 0
    return int(num) / (10 ** dec)


@st.cache_data(ttl=60, show_spinner="Cargando cobros...")
def cargar_cobros() -> pd.DataFrame:
    cfg = st.secrets["sheet"]
    resp = requests.get(cfg["api_url"], params={"token": cfg["api_token"]}, timeout=30)
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(
            "La API no devolvió JSON. Revisa que la aplicación web esté implementada "
            "con acceso 'Cualquier usuario' y que la URL termine en /exec."
        )
    if not data.get("ok"):
        raise RuntimeError(f"La API respondió: {data.get('error', 'error desconocido')}")

    valores = data.get("valores", [])
    if len(valores) < 2:
        return pd.DataFrame(columns=list(COLUMNAS) + list(COLUMNAS_OPCIONALES) + ["fila", "importe_num", "fecha_conteo"])

    encabezados = [normalizar(h) for h in valores[0]]
    idx = {}
    for clave, nombre in COLUMNAS.items():
        if normalizar(nombre) not in encabezados:
            raise KeyError(f'No se encontró la columna "{nombre}" en la hoja.')
        idx[clave] = encabezados.index(normalizar(nombre))
    for clave, nombre in COLUMNAS_OPCIONALES.items():
        if normalizar(nombre) in encabezados:
            idx[clave] = encabezados.index(normalizar(nombre))

    filas = []
    for n, fila in enumerate(valores[1:], start=2):
        fila = fila + [""] * (len(encabezados) - len(fila))
        reg = {k: str(fila[j]).strip() for k, j in idx.items()}
        for clave in COLUMNAS_OPCIONALES:
            reg.setdefault(clave, "")
        if not reg["operador"] and not reg["oportunidad"]:
            continue
        reg["fila"] = n
        filas.append(reg)

    if not filas:
        return pd.DataFrame(columns=list(COLUMNAS) + list(COLUMNAS_OPCIONALES) + ["fila", "importe_num", "fecha_conteo"])
    df = pd.DataFrame(filas)
    df["fecha"] = pd.to_datetime(df["fecha"], dayfirst=True, errors="coerce")
    df["fecha_cobro"] = pd.to_datetime(df["fecha_cobro"], dayfirst=True, errors="coerce").dt.normalize()
    # Fecha de registro FIJA (la guarda el Apps Script y no cambia al editar el cobro). Si una fila
    # aún no la tiene (el script no ha corrido), se usa la Marca temporal.
    df["fecha_registro"] = pd.to_datetime(df["fecha_registro"], dayfirst=True, errors="coerce").fillna(df["fecha"])
    # Todos los conteos y filtros de fechas van por la fecha de registro.
    df["fecha_conteo"] = df["fecha_registro"].dt.normalize()
    df["importe_num"] = df["importe"].map(parsear_importe)
    return df.sort_values(["fecha_registro", "fecha"], ascending=False).reset_index(drop=True)


def eliminar_cobro(reg) -> tuple[bool, str]:
    """Pide al Apps Script (doPost) borrar la fila, con el mismo api_token de lectura."""
    cfg = st.secrets["sheet"]
    payload = {
        "token": cfg["api_token"],
        "accion": "eliminar",
        "fila": int(reg["fila"]),
        "operador": reg["operador"],
        "oportunidad": reg["oportunidad"],
    }
    try:
        resp = requests.post(cfg["api_url"], json=payload, timeout=30)
        data = resp.json()
    except (requests.RequestException, ValueError):
        return False, "No se pudo contactar la API o no devolvió JSON. ¿Publicaste la nueva versión del Apps Script?"
    if data.get("ok"):
        return True, data.get("mensaje", "Registro eliminado.")
    return False, f"La API respondió: {data.get('error', 'error desconocido')}"


# ==========================================
# GOOGLE FORM (prellenado / embebido)
# ==========================================
def url_form(prefill: dict | None = None, embebido: bool = False) -> str:
    f = st.secrets["form"]
    base = f["url"].split("?")[0]
    params = {}
    if prefill:
        params["usp"] = "pp_url"
        for clave, valor in prefill.items():
            entry = str(f.get(f"entry_{clave}", "")).strip()
            if entry and valor:
                params[f"entry.{entry}"] = valor
    if embebido:
        params["embedded"] = "true"
    return base + ("?" + urllib.parse.urlencode(params) if params else "")


def iframe_form_autoreinicio(src: str, alto: int):
    """
    Embebe el Google Form y, cuando se envía, lo vuelve a cargar solo para registrar otro.
    El form es de una sola página: la 1ª carga del iframe es el formulario y la 2ª es
    "Se registró tu respuesta". En esa 2ª carga se muestra un aviso y se reinicia el src.
    """
    components.html(
        f"""
<div id="aviso" style="display:none;font-family:sans-serif;font-size:15px;padding:10px 14px;
     margin-bottom:8px;border-radius:8px;background:#e6f4ea;color:#1e4620;border:1px solid #9fd3ad;">
  ✅ <b>Respuesta enviada.</b> El formulario ya está listo para registrar otro cobro.
</div>
<iframe id="form" src="{html.escape(src, quote=True)}" width="100%" height="{alto}"
        frameborder="0" style="border:0"></iframe>
<script>
  const form = document.getElementById("form");
  const aviso = document.getElementById("aviso");
  const SRC = {json.dumps(src)};
  let cargas = 0;
  let ocultar = null;
  form.addEventListener("load", () => {{
    cargas += 1;
    if (cargas < 2) return;  // 1ª carga: formulario vacío / prellenado
    // 2ª carga = confirmación de envío: reinicio inmediato y aviso por unos segundos
    cargas = 0;
    form.src = SRC;
    aviso.style.display = "block";
    clearTimeout(ocultar);
    ocultar = setTimeout(() => {{ aviso.style.display = "none"; }}, 5000);
  }});
</script>
""",
        height=alto + 70,
    )


def mostrar_form(prefill: dict | None, key: str):
    st.link_button(
        "↗️ Abrir el formulario en una pestaña nueva",
        url_form(prefill),
        use_container_width=True,
    )
    iframe_form_autoreinicio(url_form(prefill, embebido=True), alto=1150)
    if st.button("🔄 Ya envié el formulario: actualizar mis datos", key=key, type="primary"):
        cargar_cobros.clear()
        st.rerun()


# ==========================================
# AUTENTICACIÓN
# ==========================================
def verificar(password_esperada, password_ingresada: str) -> bool:
    return password_esperada is not None and hmac.compare_digest(
        str(password_esperada).encode(), password_ingresada.encode()
    )


for k, v in {"autenticado": False, "usuario": None, "es_admin": False, "intentos": 0}.items():
    st.session_state.setdefault(k, v)

# ==========================================
# CORTAFUEGOS POR IP PÚBLICA
# ==========================================
st.markdown(CSS_CAMPO_IP, unsafe_allow_html=True)
ip_detectada = st.text_input(CAMPO_IP, key=CAMPO_IP, label_visibility="collapsed").strip()

if not ip_detectada:
    detectar_ip_publica()
    st.info("⏳ Validando conexión con la red corporativa...")
    st.stop()

if ip_detectada == "ERROR":
    st.error(
        "⚠️ No se pudo consultar tu IP pública (api.ipify.org). Revisa tu conexión o que la red no "
        "bloquee ese sitio y recarga la página."
    )
    st.stop()

if not validar_ip(ip_detectada):
    st.error("🚫 **ACCESO NO AUTORIZADO**")
    st.warning(
        f"No puedes ingresar a este portal desde tu red actual.\n\n"
        f"**IP detectada:** `{ip_detectada}`\n\n"
        f"La plataforma solo está disponible desde la red corporativa autorizada."
    )
    st.stop()

# ==========================================
# LOGIN
# ==========================================
if not st.session_state.autenticado:
    st.title("💶 Mis Cobros")
    st.caption(f"🌐 IP autorizada: `{ip_detectada}`")

    if st.session_state.intentos >= MAX_INTENTOS:
        st.error("🔒 Demasiados intentos fallidos. Cierra el navegador y vuelve a intentarlo más tarde.")
        st.stop()

    operadores = sorted(st.secrets["operadores"].keys())
    with st.form("login"):
        usuario = st.selectbox("Operador", ["Administrador"] + operadores, index=None,
                               placeholder="Selecciona tu nombre")
        password = st.text_input("Contraseña", type="password")
        enviar = st.form_submit_button("Ingresar", use_container_width=True)

    if enviar:
        if not usuario or not password:
            st.error("⚠️ Selecciona tu nombre y escribe la contraseña.")
        else:
            if usuario == "Administrador":
                ok = verificar(st.secrets["passwords"].get("admin_password"), password)
            else:
                ok = verificar(st.secrets["operadores"].get(usuario), password)
            if ok:
                st.session_state.update(autenticado=True, usuario=usuario,
                                        es_admin=(usuario == "Administrador"), intentos=0)
                st.rerun()
            else:
                st.session_state.intentos += 1
                restantes = MAX_INTENTOS - st.session_state.intentos
                st.error(f"❌ Contraseña incorrecta. Intentos restantes: {restantes}")
    st.stop()

# ==========================================
# APLICACIÓN
# ==========================================
usuario = st.session_state.usuario
es_admin = st.session_state.es_admin

with st.sidebar:
    st.title("💶 Mis Cobros")
    st.success(f"👤 **{usuario}**" + (" (admin)" if es_admin else ""))
    st.caption(f"🌐 IP: `{ip_detectada}`")
    if st.button("🔄 Actualizar datos", use_container_width=True):
        cargar_cobros.clear()
        st.rerun()
    if st.button("Cerrar sesión", use_container_width=True):
        for k in ("autenticado", "usuario", "es_admin"):
            st.session_state[k] = False if k != "usuario" else None
        st.rerun()

try:
    df_total = cargar_cobros()
except Exception as e:  # noqa: BLE001
    st.error(f"❌ No se pudo leer la hoja de cobros: {e}")
    st.stop()

# --- Filtro de seguridad: el operador SOLO ve lo suyo ---
if es_admin:
    opciones = [TODOS] + sorted(df_total["operador"].dropna().unique())
    ver = st.sidebar.selectbox("Ver operador", opciones)
    df = df_total if ver == TODOS else df_total[df_total["operador"] == ver]
else:
    df = df_total[df_total["operador"].map(normalizar) == normalizar(usuario)]

umbral = float(st.secrets["form"].get("umbral_alerta", 5000))

st.title("💶 Mis cobros registrados" if not es_admin else "💶 Cobros registrados")

pestanas = ["📋 Mis cobros", "✏️ Editar un cobro", "➕ Nuevo cobro"] + (["🗑️ Eliminar un cobro"] if es_admin else [])
tab_lista, tab_editar, tab_nuevo, *tab_admin = st.tabs(pestanas)


def etiqueta(i):
    r = df.loc[i]
    imp = f"{r['importe_num']:.2f} €" if pd.notna(r["importe_num"]) else "sin importe"
    fecha = r["fecha_conteo"].strftime("registro %d/%m/%Y") if pd.notna(r["fecha_conteo"]) else "—"
    pref = f"{r['operador']} · " if es_admin else ""
    return f"{pref}{r['oportunidad'] or 'sin oportunidad'} · {imp} · {r['tipo'] or 'sin tipo'} · {fecha}"

# ------------------------------------------
# TAB 1: LISTADO
# ------------------------------------------
with tab_lista:
    if df.empty:
        st.info("Aún no tienes cobros registrados.")
    else:
        st.caption("Los cobros se cuentan por la **fecha de registro**: el día en que el cobro se registró "
                   "por primera vez. Editar un cobro no cambia esa fecha.")
        c1, c2 = st.columns(2)
        fechas_validas = df["fecha_conteo"].dropna()
        if fechas_validas.empty:
            fechas_validas = pd.Series([pd.Timestamp(ahora_col().date())])
        f_min, f_max = fechas_validas.min().date(), fechas_validas.max().date()
        modo_fecha = c1.radio("Filtrar por", ["Rango de fechas", "Un día específico"], horizontal=True,
                              key="modo_fecha")
        if modo_fecha == "Un día específico":
            hoy_col = ahora_col().date()
            dia_defecto = hoy_col if f_min <= hoy_col <= f_max else f_max
            dia = c1.date_input("Día de registro", dia_defecto, min_value=f_min, max_value=f_max,
                                format="DD/MM/YYYY", key="dia_registro")
            rango = (dia, dia)
        else:
            rango = c1.date_input("Rango de fechas de registro", (f_min, f_max), min_value=f_min, max_value=f_max,
                                  format="DD/MM/YYYY", key="rango_registro")
        tipos = sorted(t for t in df["tipo"].unique() if t)
        tipos_sel = c2.multiselect("Tipo de deuda", tipos, default=tipos)
        i1, i2 = c2.columns(2)
        imp_min = i1.number_input("Importe desde (€)", min_value=0.0, value=None, step=10.0, format="%.2f",
                                  placeholder="Sin mínimo", key="importe_min")
        imp_max = i2.number_input("Importe hasta (€)", min_value=0.0, value=None, step=10.0, format="%.2f",
                                  placeholder="Sin máximo", key="importe_max")

        base_tipos = df.copy()
        if tipos_sel:
            base_tipos = base_tipos[base_tipos["tipo"].isin(tipos_sel) | (base_tipos["tipo"] == "")]
        if imp_min is not None:
            base_tipos = base_tipos[base_tipos["importe_num"] >= imp_min - 0.005]
        if imp_max is not None:
            base_tipos = base_tipos[base_tipos["importe_num"] <= imp_max + 0.005]
        vista = base_tipos
        if isinstance(rango, tuple) and len(rango) == 1:
            rango = (rango[0], rango[0])        # en el rango solo se marcó un día: se filtra ese día
        if isinstance(rango, tuple) and len(rango) == 2:
            vista = vista[(vista["fecha_conteo"].dt.date >= rango[0]) & (vista["fecha_conteo"].dt.date <= rango[1])]

        def euros(valor):
            return f"{valor:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")

        hoy = ahora_col().date()
        dia_conteo = base_tipos["fecha_conteo"].dt.date
        es_hoy = dia_conteo == hoy
        es_mes = base_tipos["fecha_conteo"].dt.to_period("M") == pd.Period(hoy, "M")
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Total cobrado", euros(vista["importe_num"].sum()), help="En el rango de fechas elegido.")
        m2.metric("Cobros", len(vista), help="En el rango de fechas elegido.")
        m3.metric("Registrado hoy", euros(base_tipos.loc[es_hoy, "importe_num"].sum()), help=f"{int(es_hoy.sum())} cobros")
        m4.metric("Registrado este mes", euros(base_tipos.loc[es_mes, "importe_num"].sum()), help=f"{int(es_mes.sum())} cobros")
        alertas = vista["importe_num"].isna() | (vista["importe_num"] > umbral)
        m5.metric("⚠️ Por revisar", int(alertas.sum()),
                  help=f"Sin importe válido o importe mayor a {umbral:,.0f} €")

        tabla = pd.DataFrame({
            "Fecha de registro": vista["fecha_registro"].dt.strftime("%d/%m/%Y %H:%M"),
            "Fecha del cobro": vista["fecha_cobro"].dt.strftime("%d/%m/%Y").fillna("—"),
            "Última edición": vista["fecha"].dt.strftime("%d/%m/%Y %H:%M")
                .where(vista["fecha"] != vista["fecha_registro"], "—"),
            **({"Operador": vista["operador"]} if es_admin else {}),
            "Id Oportunidad": vista["oportunidad"],
            "ID llamada": vista["llamada"],
            "Importe (€)": vista["importe_num"],
            "Importe escrito": vista["importe"],
            "Tipo de deuda": vista["tipo"],
            "Estado": alertas.map({True: "⚠️ Revisar", False: "✅"}),
        })
        st.dataframe(
            tabla, use_container_width=True, hide_index=True,
            column_config={"Importe (€)": st.column_config.NumberColumn(format="%.2f €")},
        )
        st.download_button(
            "📥 Descargar CSV",
            tabla.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"cobros_{usuario}_{ahora_col():%Y%m%d_%H%M}.csv".replace(" ", "_"),
            mime="text/csv",
        )

# ------------------------------------------
# TAB 2: EDITAR (reenviar el form prellenado)
# ------------------------------------------
with tab_editar:
    if df.empty:
        st.info("No hay cobros para editar.")
    else:
        sel = st.selectbox("Selecciona el cobro a corregir", df.index, format_func=etiqueta)
        reg = df.loc[sel]

        st.warning(
            "**No cambies el Operador ni el Id Oportunidad.** "
            "Con esos dos datos el sistema reconoce el registro y lo reemplaza. "
            "Si los cambias, se crea un cobro nuevo duplicado."
        )
        mostrar_form(
            {
                "operador": reg["operador"],
                "oportunidad": reg["oportunidad"],
                "llamada": reg["llamada"],
                "importe": reg["importe"],
                "tipo": reg["tipo"],
                "fecha_cobro": reg["fecha_cobro"].strftime("%Y-%m-%d") if pd.notna(reg["fecha_cobro"]) else "",
            },
            key="refresh_editar",
        )

# ------------------------------------------
# TAB 3: NUEVO COBRO
# ------------------------------------------
with tab_nuevo:
    st.caption("El formulario se abre con tu nombre ya seleccionado.")
    mostrar_form({"operador": usuario} if not es_admin else None, key="refresh_nuevo")

# ------------------------------------------
# TAB 4: ELIMINAR (SOLO ADMIN)
# ------------------------------------------
if tab_admin:
    with tab_admin[0]:
        aviso = st.session_state.pop("aviso_eliminar", None)
        if aviso:
            st.success(aviso)

        if df.empty:
            st.info("No hay cobros para eliminar.")
        else:
            sel_del = st.selectbox("Selecciona el cobro a eliminar", df.index, format_func=etiqueta, key="sel_eliminar")
            reg_del = df.loc[sel_del]
            st.dataframe(
                pd.DataFrame([{
                    "Fecha de registro": reg_del["fecha_registro"].strftime("%d/%m/%Y %H:%M") if pd.notna(reg_del["fecha_registro"]) else "—",
                    "Fecha del cobro": reg_del["fecha_cobro"].strftime("%d/%m/%Y") if pd.notna(reg_del["fecha_cobro"]) else "—",
                    "Operador": reg_del["operador"],
                    "Id Oportunidad": reg_del["oportunidad"],
                    "ID llamada": reg_del["llamada"],
                    "Importe escrito": reg_del["importe"],
                    "Tipo de deuda": reg_del["tipo"],
                }]),
                use_container_width=True, hide_index=True,
            )
            st.warning(
                "Esta acción borra la fila de la hoja de respuestas. "
                "Queda una copia en la pestaña **Eliminados** del Google Sheet."
            )
            confirmar = st.checkbox(
                f"Confirmo eliminar el cobro de **{reg_del['operador']}** "
                f"(oportunidad {reg_del['oportunidad'] or 'sin oportunidad'}).",
                key=f"confirmar_eliminar_{reg_del['fila']}",
            )
            if st.button("🗑️ Eliminar registro", type="primary", disabled=not confirmar, use_container_width=True):
                ok, msg = eliminar_cobro(reg_del)
                if ok:
                    st.session_state.aviso_eliminar = f"✅ {msg}"
                    cargar_cobros.clear()
                    st.rerun()
                else:
                    st.error(f"❌ {msg}")
