#!/usr/bin/env python3
"""Reconstrucción TEMPEST en vivo: video continuo, no imágenes sueltas.

rtl_sdr entrega IQ por stdout en flujo continuo; un búfer circular guarda
los últimos segundos y cada ~0.4 s se reconstruye la imagen desde esa
ventana deslizante. La imagen se actualiza sola mientras la pantalla
cambia (con el suavizado propio de promediar cuadros: más cuadros =
menos ruido y más estela; menos cuadros = más vivo y más ruidoso).

Antes de arrancar: detección de dongle con fallback de binario
(/usr/local/bin roto → /usr/bin) y, si se pide, barrido de armónicos con
sondas para sintonizar solo el mejor, igual que la automatización.

Uso:
  python3 tempest_live.py --mode 1920x1080@60            # ventana en vivo
  python3 tempest_live.py --mode 1920x1080@60 --freq 445.5
  python3 tempest_live.py --scan-only                    # lista canales
  python3 tempest_live.py --harmonic 3                   # canal x3 del escaneo
  python3 tempest_live.py --synthetic --seconds 6        # sin hardware

En el panel: «Escanear armónicos» llena la lista de canales con su
puntaje; seleccionar una fila (o doble clic) sintoniza ese canal en
vivo, y con el video corriendo la misma selección cambia de canal sin
detener la sesión.

Solo para medir emanaciones de tu propio equipo.
"""
import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tempest_auto as auto
import tempest_recon as tr


@dataclass
class ConfigLive:
    mode: str = "1920x1080@60"
    rtl_sdr_path: str = "rtl_sdr"
    fs: int = 2_400_000
    gain: int = 40
    freq_mhz: float = 445.5
    auto_harmonic: bool = True
    probe_seconds: float = 1.0
    max_harmonics: int = 6
    frames: int = 45           # cuadros promediados por imagen en vivo
    window_seconds: float = 2.0
    interval_s: float = 0.4    # cada cuánto se refresca la imagen
    invert: bool = False
    force_weak: bool = False
    device_index: int | None = None
    # Canal elegido por el usuario desde la lista del escaneo (xN). Si se
    # fija, el escaneo sintoniza ese armónico aunque no sea el mejor y
    # aunque puntúe débil: la selección manual manda.
    armonico_seleccionado: int | None = None


class MotorLive:
    """Ventana deslizante de IQ → imagen reconstruida, una y otra vez.

    push() recibe bytes crudos de rtl_sdr (uint8 I/Q). procesar() devuelve
    (imagen uint8, stats) o None si aún no hay ventana suficiente. El
    periodo de línea se refina en la primera imagen y se reutiliza (con
    refresco periódico) para que cada refresco sea barato.
    """

    def __init__(self, mode, fs=2_400_000, frames=45, window_seconds=2.0,
                 invert=False):
        if mode not in tr.MODOS:
            raise auto.AutoError(f"Modo desconocido: {mode}")
        self.mode = mode
        self.fs = float(fs)
        self.frames = int(frames)
        self.invert = invert
        self.max_bytes = int(window_seconds * fs) * 2
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._spl = None
        self._desde_refino = 0
        self.bytes_recibidos = 0
        self.imagenes = 0

    def push(self, datos):
        if not datos:
            return
        with self._lock:
            self._buf += datos
            self.bytes_recibidos += len(datos)
            exceso = len(self._buf) - self.max_bytes
            if exceso > 0:
                del self._buf[:exceso]

    def listo(self):
        with self._lock:
            return len(self._buf) >= self.max_bytes * 0.6

    def reiniciar(self):
        """Vacía la ventana al cambiar de canal: nada del canal anterior
        debe mezclarse en la imagen del nuevo, y el periodo de línea se
        refina de nuevo."""
        with self._lock:
            self._buf.clear()
        self._spl = None
        self._desde_refino = 0

    def procesar(self):
        with self._lock:
            datos = bytes(self._buf)
        if len(datos) < self.max_bytes * 0.6:
            return None
        arr = np.frombuffer(datos, dtype=np.uint8).astype(np.float32)
        if arr.size % 2:
            arr = arr[:-1]
        iq = ((arr[0::2] - 127.5) / 127.5
              + 1j * (arr[1::2] - 127.5) / 127.5).astype(np.complex64)
        senal = tr.demodular_am(iq)
        # Refina el periodo de línea al inicio y cada ~25 imágenes.
        spl_fijo = self._spl if self._desde_refino < 25 else None
        img, spl, cuadros = tr.reconstruir(
            senal, self.fs, tr.MODOS[self.mode], cuadros_max=self.frames,
            spl_fijo=spl_fijo)
        self._spl = spl
        self._desde_refino = 0 if spl_fijo is None else self._desde_refino + 1
        lo, hi = np.percentile(img, [1, 99])
        norm = np.clip((img - lo) / (hi - lo + 1e-12), 0, 1)
        if self.invert:
            norm = 1 - norm
        self.imagenes += 1
        return (norm * 255).astype(np.uint8), {
            "cuadros": cuadros, "muestras_linea": round(float(spl), 2),
            "ancho_efectivo": int(img.shape[1]), "imagen": self.imagenes}


def ordenar_candidatos(candidatos):
    """Canales del escaneo para mostrar/seleccionar: mejor puntaje primero,
    los que dieron error al final (siguen visibles, no seleccionables)."""
    validos = sorted((c for c in candidatos if c.puntaje_db is not None),
                     key=lambda c: c.puntaje_db, reverse=True)
    fallidos = [c for c in candidatos if c.puntaje_db is None]
    return validos + fallidos


def mejor_candidato(candidatos):
    validos = [c for c in candidatos if c.puntaje_db is not None]
    return max(validos, key=lambda c: c.puntaje_db) if validos else None


def elegir_candidato(candidatos, armonico_seleccionado=None,
                     force_weak=False):
    """Canal a sintonizar desde un escaneo ya hecho.

    Sin selección: el mejor puntaje, abortando si todos son débiles salvo
    force_weak. Con selección manual (el usuario tocó una fila): ese
    canal, aunque no sea el mejor ni supere el umbral — manda el usuario.
    """
    validos = [c for c in candidatos if c.puntaje_db is not None]
    if not validos:
        raise auto.AutoError("Ninguna sonda produjo datos; revisa antena y "
                             "que el dongle no esté ocupado.")
    if armonico_seleccionado is not None:
        for cand in candidatos:
            if cand.armonico == int(armonico_seleccionado):
                if cand.puntaje_db is None:
                    raise auto.AutoError(
                        f"El canal x{cand.armonico} ({cand.freq_mhz:.1f} MHz) "
                        f"no se pudo sondear: {cand.error or 'sin datos'}. "
                        "Elige otro canal de la lista o reescanea.")
                return cand
        raise auto.AutoError(
            f"El canal x{armonico_seleccionado} no está en el escaneo "
            f"(canales: {', '.join('x' + str(c.armonico) for c in candidatos)}). "
            "Reescanea o elige uno de la lista.")
    elegido = max(validos, key=lambda c: c.puntaje_db)
    if elegido.puntaje_db < auto.UMBRAL_SENAL_DB and not force_weak:
        raise auto.AutoError(
            f"Señal débil en todos los armónicos (mejor x{elegido.armonico} "
            f"{elegido.freq_mhz:.1f} MHz, {elegido.puntaje_db:.1f} dB). "
            "Acerca la antena al cable HDMI e imagen quieta de alto "
            "contraste, activa «continuar aunque sea débil» o selecciona "
            "un canal de la lista para verlo igual.")
    return elegido


def escanear_canales(cfg, log=lambda m: None, cancel=None, detectar=None,
                     capturar=None, puntuar=None):
    """Escaneo de canales: detecta el dongle y sondea cada armónico.

    No sintoniza nada en vivo: devuelve (binario, dongle, candidatos) con
    puntaje por canal para que el usuario seleccione cuál ver. detectar/
    capturar/puntuar son inyectables en pruebas.
    """
    if detectar is not None:
        dongle = detectar()
    else:
        dongle = auto.detectar_dongle(cfg.rtl_sdr_path, fs=cfg.fs,
                                      gain=cfg.gain, freq_mhz=cfg.freq_mhz,
                                      cancel=cancel)
    if not dongle.get("disponible"):
        raise auto.AutoError("Dongle no disponible: "
                             + (dongle.get("error") or "sin detalle"))
    if dongle.get("fallback_desde"):
        log(f"⚠ {dongle['fallback_desde']} no funcionó; usando "
            f"{dongle['binario']} como fallback.")
    log("✓ Dongle: " + (dongle.get("dispositivos") or ["RTL-SDR"])[0])
    binario = dongle["binario"]
    candidatos = auto.candidatos_armonicos(cfg.mode, cfg.max_harmonics)
    muestras = int(cfg.probe_seconds * cfg.fs)
    with tempfile.TemporaryDirectory(prefix="tempest-live-") as tmp:
        for cand in candidatos:
            if cancel is not None and cancel.is_set():
                raise auto.AutoCancelado("Cancelado durante el escaneo.")
            ruta = os.path.join(tmp, f"x{cand.armonico}.iq")
            try:
                if capturar is not None:
                    capturar(binario, cand.freq_mhz, muestras, ruta)
                else:
                    auto._capturar_subprocess(
                        binario, cand.freq_mhz, cfg.fs, cfg.gain, muestras,
                        ruta, cfg.device_index, cancel)
                if puntuar is not None:
                    puntaje, sat = puntuar(ruta, cand)
                else:
                    puntaje, sat, _ = auto.puntuar_iq(ruta, cfg.fs, cfg.mode)
                cand.puntaje_db = round(puntaje, 2)
                cand.saturacion = round(sat, 4)
                log(f"  canal x{cand.armonico} {cand.freq_mhz:.2f} MHz → "
                    f"{puntaje:.1f} dB")
            except auto.AutoCancelado:
                raise
            except Exception as exc:  # noqa: BLE001 - sonda fallida
                cand.error = str(exc)
                log(f"  canal x{cand.armonico} → error: {exc}")
    return binario, dongle, candidatos


def elegir_frecuencia(cfg, log=lambda m: None, cancel=None):
    """Detección de dongle (+ escaneo de canales si auto_harmonic o si el
    usuario seleccionó un canal).

    Devuelve (binario, freq_mhz, dongle_info, candidatos). Con
    armonico_seleccionado sintoniza ese canal del escaneo; sin él, el
    mejor. Sin escaneo devuelve candidatos=[] y la frecuencia manual.
    """
    if not cfg.auto_harmonic and cfg.armonico_seleccionado is None:
        dongle = auto.detectar_dongle(cfg.rtl_sdr_path, fs=cfg.fs,
                                      gain=cfg.gain, freq_mhz=cfg.freq_mhz,
                                      cancel=cancel)
        if not dongle.get("disponible"):
            raise auto.AutoError("Dongle no disponible: "
                                 + (dongle.get("error") or "sin detalle"))
        if dongle.get("fallback_desde"):
            log(f"⚠ {dongle['fallback_desde']} no funcionó; usando "
                f"{dongle['binario']} como fallback.")
        log("✓ Dongle: " + (dongle.get("dispositivos") or ["RTL-SDR"])[0])
        return dongle["binario"], cfg.freq_mhz, dongle, []
    binario, dongle, candidatos = escanear_canales(cfg, log=log,
                                                   cancel=cancel)
    elegido = elegir_candidato(candidatos, cfg.armonico_seleccionado,
                               cfg.force_weak)
    if cfg.armonico_seleccionado is not None:
        log(f"✓ Canal seleccionado x{elegido.armonico} · "
            f"{elegido.freq_mhz:.2f} MHz ({elegido.puntaje_db:.1f} dB)")
    else:
        log(f"✓ En vivo en x{elegido.armonico} · {elegido.freq_mhz:.2f} MHz "
            f"({elegido.puntaje_db:.1f} dB)")
    return binario, elegido.freq_mhz, dongle, candidatos


class SesionLive:
    """Hilos lector (rtl_sdr → búfer) + procesador (búfer → imágenes).

    on_frame(imagen_uint8, stats), on_status(mensaje), on_error(mensaje) y
    on_scan(candidatos, freq_actual_mhz) se llaman desde hilos: la GUI
    debe pasarlos por su cola. stop() termina rtl_sdr.

    cambiar_canal(freq_mhz, armonico) con el video corriendo: reinicia
    solo rtl_sdr en la nueva frecuencia y vacía la ventana; la sesión, el
    procesador y la ventana del panel siguen sin detenerse.
    """

    def __init__(self, cfg, on_frame, on_status=lambda m: None,
                 on_error=lambda m: None, on_scan=None):
        self.cfg = cfg
        self.on_frame = on_frame
        self.on_status = on_status
        self.on_error = on_error
        self.on_scan = on_scan or (lambda candidatos, freq: None)
        self.motor = MotorLive(cfg.mode, cfg.fs, cfg.frames,
                               cfg.window_seconds, cfg.invert)
        self.cancel = threading.Event()
        self.proc = None
        self.binario = ""
        self.freq_mhz = cfg.freq_mhz
        self.armonico_actual = cfg.armonico_seleccionado
        self.candidatos = []
        self.dongle = {}
        self._hilos = []
        self._generacion = 0        # sube en cada cambio de canal
        self._lock_canal = threading.Lock()

    @property
    def en_vivo(self):
        return self.proc is not None and not self.cancel.is_set()

    def start(self):
        hilo = threading.Thread(target=self._arrancar, daemon=True)
        hilo.start()
        self._hilos.append(hilo)

    def _lanzar_proceso(self, freq):
        """Arranca rtl_sdr en flujo a `freq` y su hilo lector."""
        cfg = self.cfg
        cmd = [self.binario]
        if cfg.device_index is not None:
            cmd += ["-d", str(int(cfg.device_index))]
        cmd += ["-f", str(int(round(freq * 1e6))), "-s", str(int(cfg.fs)),
                "-g", str(int(cfg.gain)), "-"]
        self._generacion += 1
        generacion = self._generacion
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=(os.name == "posix"))
        lector = threading.Thread(target=self._leer,
                                  args=(self.proc, generacion), daemon=True)
        lector.start()
        self._hilos.append(lector)
        return self.proc

    def _arrancar(self):
        cfg = self.cfg
        try:
            self.on_status("Detectando dongle…")
            binario, freq, dongle, candidatos = elegir_frecuencia(
                cfg, log=self.on_status, cancel=self.cancel)
            self.binario, self.freq_mhz, self.dongle = binario, freq, dongle
            self.candidatos = candidatos
            elegido = next((c for c in candidatos
                            if abs(c.freq_mhz - freq) < 0.01), None)
            self.armonico_actual = elegido.armonico if elegido else None
            if candidatos:
                self.on_scan(candidatos, freq)
            if self.cancel.is_set():
                return
            self.on_status(f"En vivo: {freq:.2f} MHz · {cfg.mode} · "
                           f"{cfg.frames} cuadros/imagen")
            with self._lock_canal:
                self._lanzar_proceso(freq)
        except Exception as exc:  # noqa: BLE001 - se reporta a la GUI
            if not self.cancel.is_set():
                self.on_error(str(exc))
            return
        procesador = threading.Thread(target=self._procesar, daemon=True)
        procesador.start()
        self._hilos.append(procesador)

    def cambiar_canal(self, freq_mhz, armonico=None):
        """Sintoniza otro canal del escaneo sin detener la sesión.

        Devuelve True si el cambio se hizo. Si la sesión aún no está en
        vivo (sin binario/proceso) devuelve False: ahí la selección se
        aplica al arrancar (freq manual o armonico_seleccionado).
        """
        freq = float(freq_mhz)
        with self._lock_canal:
            if self.cancel.is_set() or not self.binario or self.proc is None:
                return False
            if abs(freq - self.freq_mhz) < 0.001:
                self.armonico_actual = armonico
                return True
            viejo, self.proc = self.proc, None
            self._generacion += 1  # el lector viejo ya no reporta error
            if viejo is not None:
                auto._terminar(viejo)
            self.motor.reiniciar()
            self.freq_mhz = freq
            self.armonico_actual = armonico
            self.cfg.freq_mhz = freq
            self.cfg.armonico_seleccionado = armonico
            try:
                self._lanzar_proceso(freq)
            except Exception as exc:  # noqa: BLE001 - se reporta a la GUI
                self.on_error(f"No se pudo cambiar al canal "
                              f"{freq:.2f} MHz: {exc}")
                return False
        etiqueta = f"x{armonico} · " if armonico else ""
        self.on_status(f"Cambiando a canal {etiqueta}{freq:.2f} MHz… "
                       "el video sigue en vivo.")
        if self.candidatos:
            self.on_scan(self.candidatos, freq)
        return True

    def _leer(self, proc, generacion):
        try:
            while not self.cancel.is_set():
                datos = proc.stdout.read(262144)
                if not datos:
                    break
                if generacion == self._generacion:
                    self.motor.push(datos)
        except (OSError, ValueError):
            pass
        # Solo el lector del canal vigente reporta fin de flujo; el del
        # canal anterior muere por el cambio y no es un error.
        if not self.cancel.is_set() and generacion == self._generacion:
            detalle = ""
            try:
                detalle = proc.stderr.read().decode(
                    "utf-8", "replace").strip().splitlines()[-1]
            except Exception:  # noqa: BLE001
                pass
            self.on_error("rtl_sdr terminó el flujo en vivo."
                          + (f" {detalle}" if detalle else ""))

    def _procesar(self):
        while not self.cancel.is_set():
            inicio = time.time()
            try:
                resultado = self.motor.procesar()
            except Exception as exc:  # noqa: BLE001
                self.on_error(f"Error reconstruyendo en vivo: {exc}")
                return
            if resultado is not None:
                img, stats = resultado
                stats["freq_mhz"] = self.freq_mhz
                stats["armonico"] = self.armonico_actual
                self.on_frame(img, stats)
            espera = self.cfg.interval_s - (time.time() - inicio)
            if espera > 0:
                self.cancel.wait(espera)

    def stop(self):
        self.cancel.set()
        with self._lock_canal:
            self._generacion += 1
            if self.proc is not None:
                auto._terminar(self.proc)
                self.proc = None


def _ventana_sintetica(cfg, segundos):
    """En vivo sin hardware: emanación sintética en flujo continuo."""
    import tkinter as tk
    from PIL import Image, ImageTk

    motor = MotorLive(cfg.mode, cfg.fs, cfg.frames, cfg.window_seconds,
                      cfg.invert)
    crudo, _ = tr.generar_sintetico(tr.MODOS[cfg.mode], fs=cfg.fs,
                                    segundos=max(segundos, cfg.window_seconds))
    raiz = tk.Tk()
    raiz.title("TempestSDR · En vivo (sintético)")
    etiqueta = tk.Label(raiz, text="llenando ventana…")
    etiqueta.pack()
    estado = {"pos": 0, "foto": None, "inicio": time.time()}
    paso = int(cfg.fs * cfg.interval_s) * 2

    def tick():
        if time.time() - estado["inicio"] > segundos:
            raiz.destroy()
            return
        trozo = crudo[estado["pos"]:estado["pos"] + paso]
        estado["pos"] = (estado["pos"] + paso) % len(crudo)
        motor.push(trozo.tobytes())
        resultado = motor.procesar()
        if resultado is not None:
            img, stats = resultado
            im = Image.fromarray(img, mode="L")
            escala = max(1, 720 // max(1, im.width))
            im = im.resize((im.width * escala, 460), Image.NEAREST)
            estado["foto"] = ImageTk.PhotoImage(im)
            etiqueta.config(image=estado["foto"], text="")
            raiz.title(f"TempestSDR · En vivo sintético · imagen "
                       f"{stats['imagen']} · {stats['cuadros']} cuadros")
        raiz.after(int(cfg.interval_s * 1000), tick)

    tick()
    raiz.mainloop()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", default="1920x1080@60", choices=sorted(tr.MODOS))
    ap.add_argument("--rtl-sdr", default="rtl_sdr")
    ap.add_argument("--fs", type=int, default=2_400_000)
    ap.add_argument("--gain", type=int, default=40)
    ap.add_argument("--freq", type=float, default=445.5,
                    help="MHz si no se usa barrido automático")
    ap.add_argument("--no-auto-harmonic", action="store_true")
    ap.add_argument("--scan-only", action="store_true",
                    help="escanea canales, lista puntajes y sale")
    ap.add_argument("--harmonic", type=int, default=None,
                    help="canal xN del escaneo a ver en vivo (selección)")
    ap.add_argument("--frames", type=int, default=45,
                    help="cuadros promediados por imagen (menos = más vivo)")
    ap.add_argument("--interval", type=float, default=0.4)
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--force-weak", action="store_true")
    ap.add_argument("--synthetic", action="store_true",
                    help="flujo sintético sin hardware")
    ap.add_argument("--seconds", type=float, default=30.0,
                    help="duración del modo sintético")
    args = ap.parse_args(argv)
    cfg = ConfigLive(mode=args.mode, rtl_sdr_path=args.rtl_sdr, fs=args.fs,
                     gain=args.gain, freq_mhz=args.freq,
                     auto_harmonic=not args.no_auto_harmonic,
                     frames=args.frames, interval_s=args.interval,
                     invert=args.invert, force_weak=args.force_weak,
                     armonico_seleccionado=args.harmonic)
    if args.scan_only:
        try:
            _, _, candidatos = escanear_canales(cfg, log=print)
        except auto.AutoError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        mejor = mejor_candidato(candidatos)
        print("\nCanales (selecciona con --harmonic N o en el panel):")
        for cand in ordenar_candidatos(candidatos):
            if cand.puntaje_db is None:
                print(f"  x{cand.armonico:<3} {cand.freq_mhz:8.2f} MHz  "
                      f"error: {cand.error}")
            else:
                marca = " ★ mejor" if mejor and cand is mejor else ""
                debil = (" (débil)" if cand.puntaje_db < auto.UMBRAL_SENAL_DB
                         else "")
                print(f"  x{cand.armonico:<3} {cand.freq_mhz:8.2f} MHz  "
                      f"{cand.puntaje_db:5.1f} dB{marca}{debil}"
                      + (f"  {cand.nota}" if cand.nota else ""))
        return 0
    if args.synthetic:
        _ventana_sintetica(cfg, args.seconds)
        return 0
    # Ventana en vivo reutilizando el panel completo en el módulo En vivo.
    import tempest_panel as panel
    app = panel.TempestPanel()
    app.show_panel("live")
    vivo = app.panels["live"]
    vivo.mode.set(cfg.mode)
    vivo.freq.set(cfg.freq_mhz)
    vivo.gain.set(cfg.gain)
    vivo.frames.set(cfg.frames)
    vivo.auto_harmonic.set(cfg.auto_harmonic)
    vivo.invert.set(cfg.invert)
    vivo.force_weak.set(cfg.force_weak)
    vivo.armonico_seleccionado = cfg.armonico_seleccionado
    app.after(300, vivo.start)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
