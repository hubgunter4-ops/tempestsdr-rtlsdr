#!/usr/bin/env python3
"""Automatización completa de captura TEMPEST con RTL-SDR.

Flujo de un clic / un comando:
  1. Detecta el dongle RTL-SDR (rtl_test si existe; si no, microcaptura).
  2. Calcula los armónicos del modo de video y evita bandas ruidosas.
  3. Hace una captura corta («sonda») en cada armónico candidato.
  4. Puntúa cada sonda buscando la raya espectral de la tasa de línea
     (refresco × vtotal) y sus armónicos en la señal demodulada en AM.
  5. Captura larga en el mejor armónico, sin sobrescribir archivos.
  6. Reconstruye la imagen y guarda un JSON con toda la sesión.

Uso:
  python3 tempest_auto.py --mode 1920x1080@60 --duration 20
  python3 tempest_auto.py --detect-only
  python3 tempest_auto.py --mode 1024x768@60 --probe-seconds 1 --max-harmonics 6

Solo para medir emanaciones de tu propio equipo. Sin shell: rtl_sdr se
ejecuta siempre con lista de argumentos.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import armonicos as arm
import tempest_recon as tr

# Ruido blanco puntúa ~10 dB con este método (pico buscado vs mediana local);
# una emanación sintética incluso a SNR -6 dB puntúa ~16 dB. El umbral por
# defecto deja margen sin aceptar ruido puro como portadora.
UMBRAL_SENAL_DB = 13.0


class AutoError(RuntimeError):
    """Fallo del flujo automático con mensaje listo para el usuario."""


class AutoCancelado(AutoError):
    pass


@dataclass
class Candidato:
    armonico: int
    freq_mhz: float
    nota: str = ""
    puntaje_db: float | None = None
    saturacion: float | None = None
    rms: float | None = None
    error: str = ""


@dataclass
class ConfigAuto:
    mode: str = "1920x1080@60"
    rtl_sdr_path: str = "rtl_sdr"
    fs: int = 2_400_000
    gain: int = 40
    duration_s: float = 20.0
    probe_seconds: float = 1.0
    max_harmonics: int = 6
    output_dir: str = "."
    frames: int = 120
    invert: bool = False
    reconstruct: bool = True
    keep_probes: bool = False
    force_weak: bool = False
    min_score_db: float = UMBRAL_SENAL_DB
    device_index: int | None = None


@dataclass
class ResultadoAuto:
    sesion_dir: str
    iq_path: str
    png_path: str = ""
    metadata_path: str = ""
    elegido: Candidato | None = None
    candidatos: list = field(default_factory=list)
    dongle: dict = field(default_factory=dict)
    cuadros: int = 0
    muestras_linea: float = 0.0


# ---------------------------------------------------------------- dongle

def _resolver_binario(path):
    if not path:
        return None
    encontrado = shutil.which(path)
    if encontrado:
        return encontrado
    if os.path.isfile(path) and os.access(path, os.X_OK):
        return os.path.abspath(path)
    return None


RUTAS_FALLBACK = ("/usr/bin/rtl_sdr", "/usr/local/bin/rtl_sdr",
                  "/opt/homebrew/bin/rtl_sdr", "/usr/local/opt/rtl-sdr/bin/rtl_sdr")
_ERRORES_CARGA = ("undefined symbol", "symbol lookup error",
                  "cannot open shared object", "error while loading shared libraries",
                  "image not found", "library not loaded")


def _candidatos_binario(path, rutas_fallback=None):
    """Binarios a probar, en orden: el configurado y luego fallbacks.

    Caso real: /usr/local/bin/rtl_sdr compilado contra una librtlsdr nueva
    muere con «undefined symbol: rtlsdr_set_dithering» porque el cargador
    encuentra la biblioteca vieja del sistema; el rtl_sdr de la distro en
    /usr/bin sí funciona. Por eso, si el primero ni siquiera arranca, se
    prueban las demás rutas conocidas y las del PATH.
    """
    candidatos = []

    def agregar(ruta):
        if ruta and os.path.isfile(ruta) and os.access(ruta, os.X_OK):
            real = os.path.realpath(ruta)
            if real not in [os.path.realpath(c) for c in candidatos]:
                candidatos.append(ruta)

    agregar(_resolver_binario(path))
    if path and os.sep not in path:  # nombre pelado: todas las del PATH
        for carpeta in os.environ.get("PATH", "").split(os.pathsep):
            agregar(os.path.join(carpeta, path))
    for ruta in (RUTAS_FALLBACK if rutas_fallback is None else rutas_fallback):
        agregar(ruta)
    return candidatos


def _terminar(proc):
    """Termina el proceso y su grupo (un hijo puede retener el pipe)."""
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except (OSError, ProcessLookupError):
        pass
    try:
        return proc.communicate(timeout=2)[0]
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except (OSError, ProcessLookupError):
            pass
        return proc.communicate()[0]


def _error_de_carga(binario):
    """None si el binario arranca; mensaje si muere por biblioteca/símbolo."""
    try:
        proc = subprocess.Popen([binario, "-h"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                start_new_session=(os.name == "posix"))
    except OSError as exc:
        return f"no se pudo ejecutar: {exc}"
    try:
        salida, _ = proc.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        # Sigue corriendo (p. ej. rtl_test muestreando): arrancó bien.
        salida = _terminar(proc)
    salida = salida or ""
    for patron in _ERRORES_CARGA:
        if patron in salida.lower():
            return next((l.strip() for l in salida.splitlines()
                         if patron in l.lower()), patron)
    return None


def _hermano(binario, nombre):
    """Busca una herramienta hermana (rtl_test) junto a rtl_sdr o en el PATH."""
    carpeta = os.path.dirname(os.path.abspath(binario))
    for candidato in (os.path.join(carpeta, nombre),
                      os.path.join(carpeta, nombre + ".exe")):
        if os.path.isfile(candidato) and os.access(candidato, os.X_OK):
            return candidato
    return shutil.which(nombre)


def _parsear_salida_rtl(texto):
    info = {"dispositivos": [], "sintonizador": "", "error": ""}
    for linea in texto.splitlines():
        linea = linea.strip()
        m = re.match(r"^\d+:\s+(.+)$", linea)
        if m and ("RTL" in linea or "Generic" in linea or "Realtek" in linea
                  or "," in linea):
            info["dispositivos"].append(m.group(1))
        if "tuner" in linea.lower() and "found" in linea.lower():
            info["sintonizador"] = linea
        if re.search(r"no supported devices|failed to open|usb_open error|"
                     r"no devices found|error.*device", linea, re.I):
            info["error"] = linea
    return info


def detectar_dongle(rtl_sdr_path="rtl_sdr", fs=2_400_000, gain=40,
                    freq_mhz=445.5, timeout=5.0, cancel=None,
                    rutas_fallback=None):
    """Detecta el dongle antes de capturar, con fallback de binario.

    Prueba el rtl_sdr configurado y, si ni arranca (p. ej. «undefined
    symbol: rtlsdr_set_dithering» por biblioteca desparejada en
    /usr/local/bin) o no ve el dongle, sigue con /usr/bin/rtl_sdr y demás
    rutas conocidas. Con cada binario: rtl_test si existe junto a él o en
    el PATH (imprime dispositivos y sigue muestreando: se mata por timeout
    y se parsea); si no, microcaptura de 4096 muestras.

    Devuelve dict: disponible, binario, metodo, dispositivos, sintonizador,
    error, intentos (qué se probó y por qué falló) y fallback_desde si el
    binario bueno no fue el configurado. Nunca lanza por dongle ausente.
    """
    resultado = {"disponible": False, "binario": "", "metodo": "",
                 "dispositivos": [], "sintonizador": "", "error": "",
                 "intentos": [], "fallback_desde": ""}
    candidatos = _candidatos_binario(rtl_sdr_path, rutas_fallback)
    if not candidatos:
        resultado["error"] = (f"No se encontró «{rtl_sdr_path}» ni en "
                              "/usr/bin. Instala rtl-sdr o ajusta la ruta "
                              "en Administración.")
        return resultado
    configurado = candidatos[0]

    for binario in candidatos:
        if cancel is not None and cancel.is_set():
            raise AutoCancelado("Detección cancelada.")
        error_carga = _error_de_carga(binario)
        if error_carga:
            resultado["intentos"].append(
                {"binario": binario, "error": error_carga})
            continue
        intento = _detectar_con_binario(binario, fs, gain, freq_mhz,
                                        timeout, cancel)
        resultado["intentos"].append(
            {"binario": binario, "metodo": intento["metodo"],
             "error": intento["error"]})
        if intento["disponible"]:
            resultado.update(intento)
            if os.path.realpath(binario) != os.path.realpath(configurado):
                resultado["fallback_desde"] = configurado
            return resultado
        if not resultado["error"]:
            resultado.update({k: intento[k] for k in
                              ("binario", "metodo", "dispositivos",
                               "sintonizador", "error")})
    if not resultado["error"]:
        detalle = "; ".join(f"{i['binario']}: {i['error']}"
                            for i in resultado["intentos"] if i.get("error"))
        resultado["error"] = ("Ningún rtl_sdr pudo usar el dongle. " + detalle)
    return resultado


def _detectar_con_binario(binario, fs, gain, freq_mhz, timeout, cancel):
    resultado = {"disponible": False, "binario": binario, "metodo": "",
                 "dispositivos": [], "sintonizador": "", "error": ""}
    rtl_test = _hermano(binario, "rtl_test")
    if rtl_test and not _error_de_carga(rtl_test):
        resultado["metodo"] = "rtl_test"
        try:
            proc = subprocess.Popen([rtl_test], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    start_new_session=(os.name == "posix"))
        except OSError as exc:
            resultado["error"] = f"No se pudo ejecutar rtl_test: {exc}"
            return resultado
        try:
            salida, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            salida = _terminar(proc)
        if cancel is not None and cancel.is_set():
            raise AutoCancelado("Detección cancelada.")
        info = _parsear_salida_rtl(salida or "")
        resultado.update(info)
        resultado["disponible"] = bool(info["dispositivos"]) and not info["error"]
        if not resultado["disponible"] and not resultado["error"]:
            resultado["error"] = ("rtl_test no reportó ningún dongle. Revisa "
                                  "que esté conectado y no ocupado por otro "
                                  "programa (SDR++, GQRX…).")
        return resultado

    # Sin rtl_test usable: microcaptura de verificación.
    resultado["metodo"] = "microcaptura"
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".iq", prefix="tempest-detect-")
    os.close(fd)
    try:
        cmd = [binario, "-f", str(int(freq_mhz * 1e6)), "-s", str(int(fs)),
               "-g", str(int(gain)), "-n", "4096", tmp]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout + 5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            resultado["error"] = f"La microcaptura de detección falló: {exc}"
            return resultado
        info = _parsear_salida_rtl((r.stdout or "") + (r.stderr or ""))
        resultado.update({k: v for k, v in info.items() if v})
        tam = os.path.getsize(tmp) if os.path.isfile(tmp) else 0
        resultado["disponible"] = tam >= 4096 and not info["error"]
        if not resultado["disponible"] and not resultado["error"]:
            resultado["error"] = ("El dongle no entregó muestras (¿conectado? "
                                  "¿ocupado por otro programa? ¿permisos USB?).")
        return resultado
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ------------------------------------------------------------------ flujo

def candidatos_armonicos(mode, max_harmonics=6):
    """Armónicos candidatos: primero los limpios, x2 en adelante si se puede.

    El fundamental (x1) suele radiar peor con antenas cortas y cae en bandas
    bajas ruidosas; se deja como último recurso si no hay otra cosa.
    """
    if mode not in tr.MODOS:
        raise AutoError(f"Modo desconocido: {mode}. Válidos: "
                        + ", ".join(sorted(tr.MODOS)))
    pc = tr.MODOS[mode][3]
    todos = [Candidato(n, f, nota) for n, f, nota in arm.armonicos(pc)]
    limpios = [c for c in todos if not c.nota and c.armonico >= 2]
    ruidosos = [c for c in todos if c.nota and c.armonico >= 2]
    fundamental = [c for c in todos if c.armonico == 1]
    orden = limpios + ruidosos + fundamental
    return orden[:max(1, int(max_harmonics))]


def puntuar_iq(ruta, fs, mode):
    """Puntúa una sonda: raya de tasa de línea + armónicos en la AM.

    Devuelve (puntaje_db, saturacion, rms). Ruido blanco ≈ 10 dB; emanación
    real o sintética débil ≥ 16 dB. Saturación = fracción de bytes en 0/255.
    """
    datos = np.fromfile(ruta, dtype=np.uint8)
    if datos.size < 8192:
        raise AutoError(f"Sonda demasiado corta ({datos.size} bytes).")
    saturacion = float(np.mean((datos == 0) | (datos == 255)))
    iq = tr.cargar_iq(ruta)
    amp = np.abs(iq).astype(np.float64)
    rms = float(np.sqrt(np.mean(amp ** 2)))
    amp = amp - amp.mean()
    espectro = np.abs(np.fft.rfft(amp * np.hanning(len(amp))))
    freqs = np.fft.rfftfreq(len(amp), d=1.0 / fs)
    _, _, refresco, _, _, vtotal = tr.MODOS[mode]
    tasa_linea = refresco * vtotal
    resolucion = fs / len(amp)
    valores = []
    for k in range(1, 64):
        f = tasa_linea * k
        if f > fs * 0.45:
            break
        tol = max(f * 0.003, resolucion * 3)
        mascara_pico = (freqs > f - tol) & (freqs < f + tol)
        mascara_ruido = (((freqs > f * 0.95) & (freqs < f * 0.995))
                         | ((freqs > f * 1.005) & (freqs < f * 1.05)))
        if not mascara_pico.any() or not mascara_ruido.any():
            continue
        pico = espectro[mascara_pico].max()
        ruido = np.median(espectro[mascara_ruido])
        valores.append(20 * np.log10(pico / (ruido + 1e-12)))
    if not valores:
        raise AutoError("No se pudo puntuar la sonda (muestreo insuficiente).")
    puntaje = float(np.mean(valores))
    if saturacion > 0.01:  # ganancia excesiva: la AM se aplasta
        puntaje -= min(10.0, saturacion * 100)
    return puntaje, saturacion, rms


def _comando_captura(binario, freq_mhz, fs, gain, muestras, ruta,
                     device_index=None):
    cmd = [binario]
    if device_index is not None:
        cmd += ["-d", str(int(device_index))]
    cmd += ["-f", str(int(round(freq_mhz * 1e6))), "-s", str(int(fs)),
            "-g", str(int(gain)), "-n", str(int(muestras)), ruta]
    return cmd


def _capturar_subprocess(binario, freq_mhz, fs, gain, muestras, ruta,
                         device_index=None, cancel=None):
    cmd = _comando_captura(binario, freq_mhz, fs, gain, muestras, ruta,
                           device_index)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    limite = time.time() + muestras / fs + 30
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise AutoCancelado("Captura cancelada por el usuario.")
        if time.time() > limite:
            proc.kill()
            raise AutoError("rtl_sdr no terminó a tiempo; dongle ocupado o "
                            "desconectado a mitad de captura.")
        time.sleep(0.1)
    salida = proc.stdout.read() if proc.stdout else ""
    esperado = muestras * 2
    tam = os.path.getsize(ruta) if os.path.isfile(ruta) else 0
    if tam < esperado * 0.8:
        detalle = (salida or "").strip().splitlines()
        raise AutoError(
            f"Captura incompleta en {freq_mhz:.2f} MHz: {tam} de "
            f"{esperado} bytes." + (f" rtl_sdr: {detalle[-1]}" if detalle else ""))
    return tam


def _validar(cfg):
    if cfg.mode not in tr.MODOS:
        raise AutoError(f"Modo desconocido: {cfg.mode}")
    if not (250_000 <= cfg.fs <= 3_200_000):
        raise AutoError("Muestreo fuera de rango RTL-SDR (250 kHz–3.2 MHz).")
    if not (0 <= cfg.gain <= 50):
        raise AutoError("Ganancia fuera de rango (0–50 dB).")
    if not (0.3 <= cfg.probe_seconds <= 10):
        raise AutoError("Sonda fuera de rango (0.3–10 s por armónico).")
    if not (2 <= cfg.duration_s <= 300):
        raise AutoError("Duración fuera de rango (2–300 s).")
    if not (1 <= cfg.max_harmonics <= 12):
        raise AutoError("Armónicos a probar fuera de rango (1–12).")


def _ruta_unica(carpeta, nombre):
    ruta = os.path.join(carpeta, nombre)
    if not os.path.exists(ruta):
        return ruta
    base, ext = os.path.splitext(nombre)
    for i in range(2, 1000):
        ruta = os.path.join(carpeta, f"{base}-{i}{ext}")
        if not os.path.exists(ruta):
            return ruta
    raise AutoError("No se encontró nombre libre para la sesión.")


def ejecutar_auto(cfg, log=lambda m: None, progreso=lambda p, m: None,
                  cancel=None, capturar=None, detectar=None):
    """Ejecuta el flujo completo. `capturar`/`detectar` inyectables en tests.

    progreso(porcentaje 0-100, mensaje). Devuelve ResultadoAuto.
    Lanza AutoError/AutoCancelado con mensaje para el usuario.
    """
    _validar(cfg)
    cancel = cancel or threading.Event()
    os.makedirs(cfg.output_dir, exist_ok=True)
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    sesion_dir = _ruta_unica(cfg.output_dir, f"tempest-auto-{marca}")
    os.makedirs(sesion_dir)
    sondas_dir = os.path.join(sesion_dir, "sondas")
    os.makedirs(sondas_dir)
    resultado = ResultadoAuto(sesion_dir=sesion_dir, iq_path="")

    def guardar_metadata(extra=None):
        datos = {
            "fecha": datetime.now().isoformat(timespec="seconds"),
            "config": asdict(cfg),
            "dongle": resultado.dongle,
            "candidatos": [asdict(c) for c in resultado.candidatos],
            "elegido": asdict(resultado.elegido) if resultado.elegido else None,
            "iq": resultado.iq_path,
            "png": resultado.png_path,
            "cuadros": resultado.cuadros,
            "muestras_por_linea": resultado.muestras_linea,
        }
        if extra:
            datos.update(extra)
        ruta = os.path.join(sesion_dir, "sesion.json")
        with open(ruta, "w", encoding="utf-8") as fh:
            json.dump(datos, fh, indent=2, ensure_ascii=False)
        resultado.metadata_path = ruta
        return ruta

    try:
        # 1. Dongle
        progreso(2, "Detectando dongle RTL-SDR…")
        detectar_fn = detectar or (
            lambda: detectar_dongle(cfg.rtl_sdr_path, fs=cfg.fs,
                                    gain=cfg.gain, cancel=cancel))
        dongle = detectar_fn()
        resultado.dongle = dongle
        if not dongle.get("disponible"):
            raise AutoError("Dongle no disponible: "
                            + (dongle.get("error") or "sin detalle"))
        nombre = (dongle.get("dispositivos") or ["RTL-SDR"])[0]
        if dongle.get("fallback_desde"):
            log(f"⚠ {dongle['fallback_desde']} no funcionó; usando "
                f"{dongle.get('binario')} como fallback.")
        log(f"✓ Dongle detectado ({dongle.get('metodo')}): {nombre}"
            + (f" · {dongle['sintonizador']}" if dongle.get("sintonizador") else ""))
        binario = dongle.get("binario") or _resolver_binario(cfg.rtl_sdr_path)
        if capturar is None and not binario:
            raise AutoError(f"No se encontró «{cfg.rtl_sdr_path}».")

        def capturar_fn(freq_mhz, muestras, ruta):
            if capturar is not None:
                return capturar(freq_mhz, muestras, ruta)
            return _capturar_subprocess(binario, freq_mhz, cfg.fs, cfg.gain,
                                        muestras, ruta, cfg.device_index,
                                        cancel)

        # 2-4. Armónicos + sondas + puntuación
        candidatos = candidatos_armonicos(cfg.mode, cfg.max_harmonics)
        resultado.candidatos = candidatos
        log("Armónicos a probar: " + ", ".join(
            f"x{c.armonico} {c.freq_mhz:.1f} MHz" for c in candidatos))
        muestras_sonda = int(cfg.probe_seconds * cfg.fs)
        for i, cand in enumerate(candidatos):
            if cancel.is_set():
                raise AutoCancelado("Automatización cancelada.")
            progreso(5 + int(45 * i / len(candidatos)),
                     f"Sonda x{cand.armonico} · {cand.freq_mhz:.2f} MHz…")
            ruta_sonda = os.path.join(
                sondas_dir, f"x{cand.armonico}-{cand.freq_mhz:.1f}MHz.iq")
            try:
                capturar_fn(cand.freq_mhz, muestras_sonda, ruta_sonda)
                puntaje, sat, rms = puntuar_iq(ruta_sonda, cfg.fs, cfg.mode)
                cand.puntaje_db = round(puntaje, 2)
                cand.saturacion = round(sat, 4)
                cand.rms = round(rms, 4)
                log(f"  x{cand.armonico} {cand.freq_mhz:.2f} MHz → "
                    f"{puntaje:.1f} dB" + (" (saturando, baja ganancia)"
                                           if sat > 0.01 else ""))
            except AutoCancelado:
                raise
            except Exception as exc:  # sonda fallida no mata el barrido
                cand.error = str(exc)
                log(f"  x{cand.armonico} {cand.freq_mhz:.2f} MHz → error: {exc}")
            finally:
                if not cfg.keep_probes and os.path.isfile(ruta_sonda):
                    try:
                        os.unlink(ruta_sonda)
                    except OSError:
                        pass
        if not cfg.keep_probes:
            try:
                os.rmdir(sondas_dir)
            except OSError:
                pass

        validos = [c for c in candidatos if c.puntaje_db is not None]
        if not validos:
            raise AutoError("Ninguna sonda produjo datos. Revisa dongle, "
                            "antena y que ningún programa lo esté usando.")
        elegido = max(validos, key=lambda c: c.puntaje_db)
        resultado.elegido = elegido
        log(f"Mejor armónico: x{elegido.armonico} · {elegido.freq_mhz:.2f} MHz "
            f"({elegido.puntaje_db:.1f} dB)")
        if elegido.puntaje_db < cfg.min_score_db and not cfg.force_weak:
            guardar_metadata({"estado": "senal_debil"})
            raise AutoError(
                f"Señal débil en todos los armónicos (mejor "
                f"{elegido.puntaje_db:.1f} dB < {cfg.min_score_db:.0f} dB). "
                "Acerca la antena al cable HDMI, pon imagen quieta de alto "
                "contraste y reintenta; o activa «continuar aunque sea débil».")

        # 5. Captura larga
        progreso(55, f"Capturando {cfg.duration_s:g} s en "
                     f"x{elegido.armonico} · {elegido.freq_mhz:.2f} MHz…")
        iq_path = _ruta_unica(
            sesion_dir,
            f"captura-{cfg.mode.replace('@', '_')}-x{elegido.armonico}-"
            f"{elegido.freq_mhz:.1f}MHz.iq")
        resultado.iq_path = iq_path
        tam = capturar_fn(elegido.freq_mhz, int(cfg.duration_s * cfg.fs),
                          iq_path)
        log(f"✓ Captura completa: {iq_path} ({tam / 1e6:.1f} MB)")

        # 6. Reconstrucción
        if cfg.reconstruct:
            if cancel.is_set():
                raise AutoCancelado("Cancelado antes de reconstruir; la "
                                    "captura IQ quedó guardada.")
            progreso(85, "Reconstruyendo imagen…")
            iq = tr.cargar_iq(iq_path)
            senal = tr.demodular_am(iq)
            img, spl, cuadros = tr.reconstruir(
                senal, float(cfg.fs), tr.MODOS[cfg.mode],
                cuadros_max=cfg.frames)
            png_path = os.path.splitext(iq_path)[0] + ".png"
            tr.guardar_png(img, png_path, invertir=cfg.invert)
            resultado.png_path = png_path
            resultado.cuadros = cuadros
            resultado.muestras_linea = round(float(spl), 2)
            log(f"✓ Imagen reconstruida: {png_path} ({cuadros} cuadros, "
                f"{spl:.2f} muestras/línea)")

        guardar_metadata({"estado": "ok"})
        progreso(100, "Automatización completa.")
        return resultado
    except AutoError:
        if not resultado.metadata_path:
            try:
                guardar_metadata({"estado": "error"})
            except OSError:
                pass
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", default="1920x1080@60", choices=sorted(tr.MODOS))
    ap.add_argument("--rtl-sdr", default="rtl_sdr", help="ruta de rtl_sdr")
    ap.add_argument("--fs", type=int, default=2_400_000)
    ap.add_argument("--gain", type=int, default=40)
    ap.add_argument("--duration", type=float, default=20.0,
                    help="segundos de captura larga")
    ap.add_argument("--probe-seconds", type=float, default=1.0,
                    help="segundos de sonda por armónico")
    ap.add_argument("--max-harmonics", type=int, default=6)
    ap.add_argument("--frames", type=int, default=120)
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--device", type=int, default=None, help="índice -d")
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--no-recon", action="store_true")
    ap.add_argument("--keep-probes", action="store_true")
    ap.add_argument("--force-weak", action="store_true",
                    help="captura aunque la mejor sonda sea débil")
    ap.add_argument("--detect-only", action="store_true",
                    help="solo detecta el dongle y sale")
    args = ap.parse_args(argv)

    if args.detect_only:
        info = detectar_dongle(args.rtl_sdr, fs=args.fs, gain=args.gain)
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0 if info["disponible"] else 1

    cfg = ConfigAuto(mode=args.mode, rtl_sdr_path=args.rtl_sdr, fs=args.fs,
                     gain=args.gain, duration_s=args.duration,
                     probe_seconds=args.probe_seconds,
                     max_harmonics=args.max_harmonics, output_dir=args.out_dir,
                     frames=args.frames, invert=args.invert,
                     reconstruct=not args.no_recon,
                     keep_probes=args.keep_probes, force_weak=args.force_weak,
                     device_index=args.device)
    try:
        r = ejecutar_auto(cfg, log=print,
                          progreso=lambda p, m: print(f"[{p:3d}%] {m}"))
    except AutoError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Sesión: {r.sesion_dir}\nIQ: {r.iq_path}"
          + (f"\nPNG: {r.png_path}" if r.png_path else "")
          + f"\nMetadata: {r.metadata_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
