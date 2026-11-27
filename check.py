#!/usr/bin/env python3
"""Vigila fichas de tiendas y avisa por Telegram y/o WhatsApp cuando hay stock.

Variables de entorno (todas opcionales; se usa la que esté configurada):
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID   -> aviso por Telegram
  WHATSAPP_PHONE, WHATSAPP_APIKEY    -> aviso por WhatsApp (CallMeBot)
  RONDAS=2, PAUSA_SEGUNDOS=150      -> repite la comprobación dentro de la misma ejecución
  RESUMEN_SEMANAL=1                  -> los lunes a primera hora manda un "sigo vigilando"
  PRUEBA_AVISO=1                     -> manda un mensaje de prueba y termina
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "tiendas.json"
ESTADO = BASE / "estado.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,de;q=0.7,it;q=0.6,en;q=0.5",
}

CAPTCHA = (r"validatecaptcha|enter the characters you see|saisissez les caracteres|geben sie die zeichen|"
           r"inserisci i caratteri|introduce los caracteres|type the characters")

HAY, NO_HAY, BLOQUEADA, DUDA = "HAY STOCK", "sin stock", "bloqueada", "no se sabe"


def normaliza(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c)).lower()


def texto_visible(pagina: str) -> str:
    pagina = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", pagina)
    pagina = re.sub(r"(?s)<[^>]+>", " ", pagina)
    return normaliza(re.sub(r"\s+", " ", html.unescape(pagina)))


def contiene(texto: str, palabras) -> str | None:
    for p in palabras:
        if normaliza(p) in texto:
            return p
    return None


# ---------------------------------------------------------------- lectores
def lee_game(raw: str, texto: str):
    agotado = contiene(texto, ["agotado", "avisame cuando haya stock"])
    if agotado:
        return NO_HAY, f"pone '{agotado}'"
    boton = contiene(texto, ["reservar", "anadir a la cesta", "comprar ahora", "comprar"])
    if boton:
        precio = re.search(r"(\d{2,3}[.,]\d{2})\s*€", texto)
        return HAY, f"botón '{boton}'" + (f" · {precio.group(1)} €" if precio else "")
    return DUDA, "no aparece ni 'Agotado' ni botón de compra"


def lee_amazon(raw: str, texto: str):
    hay_boton = re.search(r'id="(add-to-cart-button|buy-now-button|preorder-button)', raw)
    agotado = contiene(texto, [
        "no disponible", "temporalmente sin stock", "actuellement indisponible",
        "derzeit nicht verfugbar", "momentaneamente non disponibile", "non disponibile",
        "currently unavailable", "temporarily out of stock",
    ])
    if hay_boton:
        precio = re.search(r'class="a-offscreen">\s*([^<]{3,20})<', raw)
        vendedor = re.search(r'id="sellerProfileTriggerId"[^>]*>([^<]+)<', raw)
        extra = []
        if precio:
            extra.append(html.unescape(precio.group(1)).replace("\xa0", " ").strip())
        if vendedor:
            extra.append("vendido por " + vendedor.group(1).strip())
        return HAY, "botón de compra/reserva" + (" · " + " · ".join(extra) if extra else "")
    if agotado:
        return NO_HAY, f"pone '{agotado}'"
    return DUDA, "sin botón de compra"


def lee_generico(raw: str, texto: str, tienda: dict):
    no = contiene(texto, tienda.get("sin_stock", ["agotado", "sin stock", "no disponible", "indisponible"]))
    if no:
        return NO_HAY, f"pone '{no}'"
    si = contiene(texto, tienda.get("hay_stock", ["reservar", "anadir al carrito", "anadir a la cesta", "comprar"]))
    if si:
        return HAY, f"pone '{si}'"
    return DUDA, "no encuentro ninguna de las palabras"


def comprueba(tienda: dict, debe_contener) -> tuple[str, str]:
    try:
        r = requests.get(tienda["url"], headers=HEADERS, timeout=30)
    except requests.RequestException as e:
        return BLOQUEADA, f"no abre ({e.__class__.__name__})"
    if r.status_code in (403, 429, 503):
        return BLOQUEADA, f"HTTP {r.status_code}"
    if r.status_code == 404:
        return DUDA, "la ficha ya no existe (404)"
    if r.status_code != 200:
        return DUDA, f"HTTP {r.status_code}"
    raw = r.text
    texto = texto_visible(raw)
    titulo = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    titulo = normaliza(html.unescape(titulo.group(1))) if titulo else texto[:3000]
    tipo = tienda.get("tipo", "generico")
    if tipo == "amazon" and re.search(CAPTCHA, normaliza(raw)):
        return BLOQUEADA, "Amazon ha pedido captcha"
    if debe_contener and not contiene(titulo + " " + texto[:5000], debe_contener):
        return DUDA, "la página no parece ser la edición coleccionista"
    if tipo == "game":
        return lee_game(raw, texto)
    if tipo == "amazon":
        return lee_amazon(raw, texto)
    return lee_generico(raw, texto, tienda)


# ---------------------------------------------------------------- avisos
def avisa(mensaje: str) -> bool:
    enviado = False
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat, "text": mensaje, "disable_web_page_preview": "true"},
                timeout=20,
            )
            print("Telegram:", r.status_code, r.text[:200])
            enviado |= r.ok
        except requests.RequestException as e:
            print("Telegram falló:", e)
    phone, key = os.getenv("WHATSAPP_PHONE"), os.getenv("WHATSAPP_APIKEY")
    if phone and key:
        try:
            url = ("https://api.callmebot.com/whatsapp.php?phone=" + urllib.parse.quote(phone)
                   + "&text=" + urllib.parse.quote(mensaje) + "&apikey=" + urllib.parse.quote(key))
            r = requests.get(url, timeout=30)
            print("WhatsApp:", r.status_code, r.text[:200])
            enviado |= r.ok
        except requests.RequestException as e:
            print("WhatsApp falló:", e)
    if not enviado:
        print("AVISO (sin canal configurado o falló el envío):\n" + mensaje)
    return enviado


def main() -> int:
    if os.getenv("PRUEBA_AVISO") == "1":
        ok = avisa("✅ Prueba de la alerta de Stranger than Heaven: si lees esto, los avisos funcionan.")
        return 0 if ok else 1

    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    estado = json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else {}
    ahora = dt.datetime.now(dt.timezone.utc)
    rondas = max(1, int(os.getenv("RONDAS", "1")))
    pausa = int(os.getenv("PAUSA_SEGUNDOS", "150"))
    resumen = []
    for n in range(rondas):
        if n:
            print(f"--- esperando {pausa} s para la ronda {n + 1}/{rondas}")
            time.sleep(pausa)
        resumen = ronda(config, estado)
        ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if os.getenv("RESUMEN_SEMANAL") == "1" and ahora.weekday() == 0 and ahora.hour == 7 and ahora.minute < 10:
        avisa("👀 Sigo vigilando la coleccionista de Stranger than Heaven:\n" + "\n".join(resumen))
    return 0


def ronda(config: dict, estado: dict) -> list:
    nuevos, resumen = [], []
    for t in config["tiendas"]:
        clave = f"{t['nombre']} · {t['plataforma']}"
        res, detalle = comprueba(t, [normaliza(x) for x in config.get("debe_contener", [])])
        resumen.append(f"{clave}: {res} ({detalle})")
        print(f"[{res:>10}] {clave} — {detalle}")
        antes = estado.get(clave, {}).get("estado")
        if res == HAY and antes != HAY:
            nuevos.append(f"🎮 {t['plataforma']} — {t['nombre']}\n{detalle}\n{t['url']}")
        estado[clave] = {"estado": res, "detalle": detalle}
        time.sleep(1)

    if nuevos:
        avisa("🚨 ¡Hay stock de la coleccionista de Stranger than Heaven!\n\n" + "\n\n".join(nuevos))
    return resumen


if __name__ == "__main__":
    sys.exit(main())
