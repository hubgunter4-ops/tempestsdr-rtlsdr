#!/usr/bin/env python3
"""Panel Tkinter para reconstrucción de video por emanaciones (TEMPEST) con RTL-SDR.

Módulos (barra lateral):
  - Captura: graba IQ con rtl_sdr; «Automatizar captura» detecta el
    dongle, prueba armónicos con sondas, captura en el mejor y reconstruye.
  - Armónicos: calcula frecuencias de emanación según el modo de video.
  - Reconstrucción: convierte una captura IQ en imagen.
  - Prueba sintética: valida el flujo sin hardware.
  - Marauder (ESP32): monitor serial de la NodeMCU-32S con comandos
    defensivos de detección (scanap, packetcount, sniffdeauth, sniffesp…).
  - Administración: rutas, valores por defecto y diagnóstico.

Requiere: Python 3, tkinter, numpy, Pillow. Para capturar: rtl_sdr en el PATH
(Windows: drivers con Zadig). Uso previsto: medir tu propio equipo.

  python3 tempest_panel.py
"""
import glob
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import armonicos as arm
import tempest_auto as auto
import tempest_live as live
import tempest_recon as tr
import yagi

BASE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(BASE, "settings.json")
DEFAULT_SETTINGS = {
    "rtl_sdr_path": "rtl_sdr",
    "fs": 2_400_000,
    "gain": 40,
    "output_dir": BASE,
    "mode": "1920x1080@60",
    "freq_mhz": 445.5,
    "duration_s": 20,
    "marauder_port": "",
    "marauder_baud": 115200,
    "auto_probe_seconds": 1.0,
    "auto_max_harmonics": 6,
    "auto_reconstruct": True,
    "auto_keep_probes": False,
    "auto_force_weak": False,
    "live_frames": 45,
    "live_freq_mhz": 445.5,
    "live_harmonic": None,
}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            s.update(json.load(fh))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
            json.dump(s, fh, indent=2, ensure_ascii=False)
    except OSError:
        pass


class PanelBase(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=12)
        self.app = app

    def log(self, msg):
        self.app.log(msg)


class CapturaPanel(PanelBase):
    def __init__(self, master, app):
        super().__init__(master, app)
        s = app.settings
        self.proc = None
        self.auto_running = False
        self.auto_cancel = threading.Event()
        self.start_time = None
        self.duration = tk.DoubleVar(value=s["duration_s"])

        ttk.Label(self, text="Captura IQ con RTL-SDR", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Modo de video:").grid(row=1, column=0, sticky="e")
        self.mode = ttk.Combobox(self, values=sorted(tr.MODOS), state="readonly", width=18)
        self.mode.set(s["mode"])
        self.mode.grid(row=1, column=1, sticky="w")
        self.mode.bind("<<ComboboxSelected>>", lambda e: self.refresh_harmonics())

        ttk.Label(self, text="Armónico:").grid(row=1, column=2, sticky="e")
        self.harmonic = ttk.Combobox(self, state="readonly", width=26)
        self.harmonic.grid(row=1, column=3, sticky="w")
        self.harmonic.bind("<<ComboboxSelected>>", lambda e: self.apply_harmonic())

        ttk.Label(self, text="Frecuencia (MHz):").grid(row=2, column=0, sticky="e", pady=4)
        self.freq = tk.DoubleVar(value=s["freq_mhz"])
        ttk.Entry(self, textvariable=self.freq, width=14).grid(row=2, column=1, sticky="w")

        ttk.Label(self, text="Muestreo (Hz):").grid(row=2, column=2, sticky="e")
        self.fs = tk.IntVar(value=s["fs"])
        ttk.Entry(self, textvariable=self.fs, width=14).grid(row=2, column=3, sticky="w")

        ttk.Label(self, text="Ganancia (dB):").grid(row=3, column=0, sticky="e", pady=4)
        self.gain = tk.IntVar(value=s["gain"])
        ttk.Spinbox(self, from_=0, to=50, textvariable=self.gain, width=8).grid(
            row=3, column=1, sticky="w")

        ttk.Label(self, text="Duración (s):").grid(row=3, column=2, sticky="e")
        ttk.Spinbox(self, from_=2, to=300, textvariable=self.duration, width=8).grid(
            row=3, column=3, sticky="w")

        ttk.Label(self, text="Archivo IQ:").grid(row=4, column=0, sticky="e", pady=4)
        self.outfile = tk.StringVar(value=os.path.join(s["output_dir"], "captura.iq"))
        ttk.Entry(self, textvariable=self.outfile, width=44).grid(
            row=4, column=1, columnspan=2, sticky="we")
        ttk.Button(self, text="Examinar…", command=self.pick_file).grid(row=4, column=3)

        self.btn_start = ttk.Button(self, text="▶ Iniciar captura", command=self.start)
        self.btn_start.grid(row=5, column=1, pady=12, sticky="w")
        self.btn_stop = ttk.Button(self, text="■ Detener", command=self.stop, state="disabled")
        self.btn_stop.grid(row=5, column=2, pady=12, sticky="w")
        self.btn_auto = ttk.Button(self, text="⚡ Automatizar captura",
                                   command=self.start_auto)
        self.btn_auto.grid(row=5, column=3, pady=12, sticky="w")

        self.progress = ttk.Progressbar(self, maximum=100)
        self.progress.grid(row=6, column=0, columnspan=4, sticky="we")

        self.warn = ttk.Label(self, foreground="#b00")
        self.warn.grid(row=7, column=0, columnspan=4, sticky="w", pady=6)

        ttk.Label(self, text="Consejo: antena pegada al cable HDMI, imagen quieta y de alto "
                             "contraste en pantalla durante la captura.",
                  wraplength=560, foreground="#555").grid(
            row=8, column=0, columnspan=4, sticky="w", pady=4)

        auto_frame = ttk.LabelFrame(
            self, text="Automatización: dongle → armónicos → captura → reconstrucción",
            padding=8)
        auto_frame.grid(row=9, column=0, columnspan=4, sticky="we", pady=8)
        self.dongle_status = ttk.Label(auto_frame, text="Dongle: sin detectar todavía")
        self.dongle_status.grid(row=0, column=0, columnspan=3, sticky="w")
        self.btn_detect = ttk.Button(auto_frame, text="🔍 Detectar dongle",
                                     command=self.detect_dongle)
        self.btn_detect.grid(row=0, column=3, sticky="e")
        ttk.Label(auto_frame, text="Sonda por armónico (s):").grid(
            row=1, column=0, sticky="e", pady=4)
        self.auto_probe = tk.DoubleVar(value=s["auto_probe_seconds"])
        ttk.Spinbox(auto_frame, from_=0.3, to=10, increment=0.5,
                    textvariable=self.auto_probe, width=7).grid(row=1, column=1, sticky="w")
        ttk.Label(auto_frame, text="Armónicos a probar:").grid(
            row=1, column=2, sticky="e")
        self.auto_max = tk.IntVar(value=s["auto_max_harmonics"])
        ttk.Spinbox(auto_frame, from_=1, to=12, textvariable=self.auto_max,
                    width=7).grid(row=1, column=3, sticky="w")
        self.auto_recon = tk.BooleanVar(value=s["auto_reconstruct"])
        ttk.Checkbutton(auto_frame, text="Reconstruir al terminar",
                        variable=self.auto_recon).grid(row=2, column=0, columnspan=2, sticky="w")
        self.auto_keep = tk.BooleanVar(value=s["auto_keep_probes"])
        ttk.Checkbutton(auto_frame, text="Conservar sondas IQ",
                        variable=self.auto_keep).grid(row=2, column=2, sticky="w")
        self.auto_force = tk.BooleanVar(value=s["auto_force_weak"])
        ttk.Checkbutton(auto_frame, text="Continuar aunque la señal sea débil",
                        variable=self.auto_force).grid(row=3, column=0, columnspan=3, sticky="w")
        self.auto_status = ttk.Label(auto_frame, text="", foreground="#555",
                                     wraplength=560)
        self.auto_status.grid(row=4, column=0, columnspan=4, sticky="w", pady=4)
        auto_frame.columnconfigure(0, weight=1)

        self.columnconfigure(1, weight=1)
        self.refresh_harmonics()
        self.check_tool()

    def check_tool(self):
        path = self.app.settings["rtl_sdr_path"]
        if shutil.which(path) is None and not os.path.isfile(path):
            self.warn.config(text=f"⚠ No se encontró «{path}». Instala rtl-sdr o ajusta la "
                                  "ruta en Administración. El resto de paneles sí funciona.")
        else:
            self.warn.config(text="")

    def refresh_harmonics(self):
        pc = tr.MODOS[self.mode.get()][3]
        self.harmonics = arm.armonicos(pc)
        self.harmonic["values"] = [
            f"x{n} · {f:.2f} MHz" + (f" ({nota})" if nota else "")
            for n, f, nota in self.harmonics
        ]
        if self.harmonics:
            self.harmonic.current(min(2, len(self.harmonics) - 1))
            self.apply_harmonic()

    def apply_harmonic(self):
        idx = self.harmonic.current()
        if 0 <= idx < len(self.harmonics):
            self.freq.set(round(self.harmonics[idx][1], 3))

    def set_freq_mhz(self, mhz):
        self.freq.set(round(mhz, 3))
        self.log(f"Frecuencia de captura fijada en {mhz:.2f} MHz desde Armónicos.")

    def pick_file(self):
        ruta = filedialog.asksaveasfilename(
            title="Archivo IQ de salida", defaultextension=".iq",
            filetypes=[("IQ crudo", "*.iq"), ("Todos", "*.*")])
        if ruta:
            self.outfile.set(ruta)

    def start(self):
        if self.proc is not None or self.auto_running:
            return
        vivo = self.app.panels.get("live")
        if vivo is not None and vivo.running:
            messagebox.showwarning("Captura", "El en vivo está usando el "
                                              "dongle; detenlo primero.")
            return
        path = self.app.settings["rtl_sdr_path"]
        freq_hz = int(self.freq.get() * 1e6)
        samples = int(self.duration.get() * self.fs.get())
        cmd = [path, "-f", str(freq_hz), "-s", str(self.fs.get()),
               "-g", str(self.gain.get()), "-n", str(samples), self.outfile.get()]
        self.log("Capturando: " + " ".join(cmd))
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True)
        except OSError as exc:
            messagebox.showerror("Captura", f"No se pudo ejecutar rtl_sdr: {exc}")
            return
        self.start_time = time.time()
        self.btn_start.config(state="disabled")
        self.btn_auto.config(state="disabled")
        self.btn_stop.config(state="normal")
        threading.Thread(target=self._watch, args=(self.outfile.get(),), daemon=True).start()
        self._tick()

    def _watch(self, outfile):
        out, _ = self.proc.communicate()
        self.app.queue.put(("log", out.strip()[-2000:] if out else ""))
        self.app.queue.put(("capture_done", outfile))

    def _tick(self):
        if self.proc is None:
            return
        elapsed = time.time() - self.start_time
        self.progress["value"] = min(100, 100 * elapsed / max(1, self.duration.get()))
        if self.proc.poll() is None:
            self.after(200, self._tick)

    def stop(self):
        if self.auto_running:
            self.auto_cancel.set()
            self.auto_status.config(text="Cancelando automatización…")
            self.log("Cancelación de automatización solicitada.")
        if self.proc is not None:
            self.proc.terminate()
            self.log("Captura detenida por el usuario.")

    def detect_dongle(self):
        self.btn_detect.config(state="disabled")
        self.dongle_status.config(text="Dongle: detectando…")
        path = self.app.settings["rtl_sdr_path"]
        fs, gain = self.fs.get(), self.gain.get()

        def work():
            info = auto.detectar_dongle(path, fs=fs, gain=gain)
            self.app.queue.put(("dongle_status", info))

        threading.Thread(target=work, daemon=True).start()

    def _adoptar_fallback(self, info):
        """Si el rtl_sdr bueno fue el fallback, se guarda como ruta oficial."""
        if info.get("fallback_desde") and info.get("binario"):
            self.app.settings["rtl_sdr_path"] = info["binario"]
            save_settings(self.app.settings)
            admin = self.app.panels.get("admin")
            if admin is not None:
                admin.rtl_path.set(info["binario"])
            self.check_tool()
            self.log(f"⚠ {info['fallback_desde']} está roto (biblioteca "
                     f"desparejada); ruta guardada: {info['binario']}")

    def on_dongle_status(self, info):
        self.btn_detect.config(state="normal")
        self._adoptar_fallback(info)
        if info.get("disponible"):
            nombre = (info.get("dispositivos") or ["RTL-SDR"])[0]
            extra = f" · {info['sintonizador']}" if info.get("sintonizador") else ""
            self.dongle_status.config(
                text=f"Dongle: ✓ {nombre} ({info.get('metodo')}){extra}")
            self.log(f"Dongle detectado: {nombre}{extra}")
        else:
            self.dongle_status.config(
                text=f"Dongle: ✗ {info.get('error') or 'no disponible'}")
            self.log("Dongle no disponible: " + (info.get("error") or ""))

    def start_auto(self):
        if self.proc is not None or self.auto_running:
            return
        vivo = self.app.panels.get("live")
        if vivo is not None and vivo.running:
            messagebox.showwarning("Automatización", "El en vivo está "
                                                     "usando el dongle; "
                                                     "detenlo primero.")
            return
        # Valores Tk leídos en el hilo principal.
        try:
            cfg = auto.ConfigAuto(
                mode=self.mode.get(),
                rtl_sdr_path=self.app.settings["rtl_sdr_path"],
                fs=int(self.fs.get()), gain=int(self.gain.get()),
                duration_s=float(self.duration.get()),
                probe_seconds=float(self.auto_probe.get()),
                max_harmonics=int(self.auto_max.get()),
                output_dir=self.app.settings["output_dir"],
                frames=int(self.app.panels["recon"].frames.get()),
                invert=bool(self.app.panels["recon"].invert.get()),
                reconstruct=bool(self.auto_recon.get()),
                keep_probes=bool(self.auto_keep.get()),
                force_weak=bool(self.auto_force.get()))
            auto._validar(cfg)
        except Exception as exc:  # noqa: BLE001 - valores del formulario
            messagebox.showerror("Automatización", str(exc))
            return
        self.auto_running = True
        self.auto_cancel = threading.Event()
        self.btn_start.config(state="disabled")
        self.btn_auto.config(state="disabled")
        self.btn_detect.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.progress["value"] = 0
        self.auto_status.config(text="Iniciando automatización…")
        self.log("⚡ Automatización: dongle → sondas por armónico → "
                 "captura larga → reconstrucción.")
        cancel = self.auto_cancel

        def work():
            try:
                resultado = auto.ejecutar_auto(
                    cfg,
                    log=lambda m: self.app.queue.put(("log", m)),
                    progreso=lambda p, m: self.app.queue.put(
                        ("auto_progress", (p, m))),
                    cancel=cancel)
                self.app.queue.put(("auto_done", (resultado, "")))
            except Exception as exc:  # noqa: BLE001 - se reporta al usuario
                self.app.queue.put(("auto_done", (None, str(exc))))

        threading.Thread(target=work, daemon=True).start()

    def on_auto_progress(self, payload):
        pct, msg = payload
        self.progress["value"] = pct
        self.auto_status.config(text=msg)

    def on_auto_done(self, payload):
        resultado, error = payload
        self.auto_running = False
        self.btn_start.config(state="normal")
        self.btn_auto.config(state="normal")
        self.btn_detect.config(state="normal")
        self.btn_stop.config(state="disabled")
        if error or resultado is None:
            self.auto_status.config(text=f"Automatización detenida: {error}")
            self.log(f"Automatización detenida: {error}")
            return
        self.progress["value"] = 100
        if resultado.elegido is not None:
            self.freq.set(round(resultado.elegido.freq_mhz, 3))
            self.dongle_status.config(
                text="Dongle: ✓ " + ((resultado.dongle.get("dispositivos")
                                       or ["RTL-SDR"])[0]))
        self._adoptar_fallback(resultado.dongle)
        self.outfile.set(resultado.iq_path)
        recon = self.app.panels["recon"]
        recon.set_iq(resultado.iq_path)
        recon.mode.set(self.mode.get())
        recon.fs.set(self.fs.get())
        if resultado.png_path:
            recon.out.set(resultado.png_path)
            self.auto_status.config(
                text=f"✓ Completo: {resultado.png_path} · sesión en "
                     f"{resultado.sesion_dir}")
            self.app.show_panel("recon")
            recon.show_preview(resultado.png_path)
        else:
            self.auto_status.config(
                text=f"✓ Captura lista: {resultado.iq_path} · sesión en "
                     f"{resultado.sesion_dir}")

    def on_done(self, ruta):
        self.proc = None
        self.progress["value"] = 100
        self.btn_start.config(state="normal")
        self.btn_auto.config(state="normal")
        self.btn_stop.config(state="disabled")
        tam = os.path.getsize(ruta) if os.path.isfile(ruta) else 0
        self.log(f"Captura terminada: {ruta} ({tam/1e6:.1f} MB). "
                 "Pásala al panel Reconstrucción.")
        self.app.panels["recon"].set_iq(ruta)


class ArmonicosPanel(PanelBase):
    def __init__(self, master, app):
        super().__init__(master, app)
        ttk.Label(self, text="Armónicos del reloj de píxel", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 10))

        self.w = tk.IntVar(value=1920)
        self.h = tk.IntVar(value=1080)
        self.hz = tk.DoubleVar(value=60)
        for col, (label, var) in enumerate(
                [("Ancho:", self.w), ("Alto:", self.h), ("Refresco (Hz):", self.hz)]):
            ttk.Label(self, text=label).grid(row=1, column=col * 2, sticky="e")
            ttk.Entry(self, textvariable=var, width=9).grid(row=1, column=col * 2 + 1, sticky="w")

        ttk.Label(self, text="o reloj de píxel directo (MHz):").grid(
            row=2, column=0, columnspan=2, sticky="e", pady=6)
        self.pc = tk.DoubleVar(value=0)
        ttk.Entry(self, textvariable=self.pc, width=9).grid(row=2, column=2, sticky="w")
        ttk.Button(self, text="Calcular", command=self.calculate).grid(row=2, column=3)

        self.tree = ttk.Treeview(self, columns=("n", "f", "nota"), show="headings", height=14)
        for col, txt, width in [("n", "Armónico", 90), ("f", "Frecuencia (MHz)", 160),
                                ("nota", "Nota", 300)]:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=width)
        self.tree.grid(row=3, column=0, columnspan=6, sticky="nsew", pady=8)
        self.tree.bind("<Double-1>", lambda e: self.send_to_capture())

        ttk.Button(self, text="Enviar frecuencia a Captura",
                   command=self.send_to_capture).grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Label(self, text="Doble clic en una fila también la envía. Busca la portadora que "
                             "desaparece al apagar la pantalla.",
                  foreground="#555").grid(row=4, column=2, columnspan=4, sticky="w")
        self.rowconfigure(3, weight=1)
        self.columnconfigure(5, weight=1)
        self.rows = []
        self.calculate()

    def calculate(self):
        pc = self.pc.get()
        if pc <= 0:
            modo = tr.MODOS.get(f"{self.w.get()}x{self.h.get()}@{int(self.hz.get())}")
            pc = modo[3] if modo else arm.pixel_clock_cvt_rb(
                self.w.get(), self.h.get(), self.hz.get())
        self.rows = arm.armonicos(pc)
        for item in self.tree.get_children():
            self.tree.delete(item)
        for n, f, nota in self.rows:
            self.tree.insert("", "end", values=(f"x{n}", f"{f:.2f}", nota))
        self.log(f"Armónicos calculados para reloj de píxel {pc:.2f} MHz.")

    def send_to_capture(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Armónicos", "Selecciona primero una fila.")
            return
        idx = self.tree.index(sel[0])
        mhz = self.rows[idx][1]
        self.app.panels["captura"].set_freq_mhz(mhz)
        self.app.show_panel("captura")


class LivePanel(PanelBase):
    """Reconstrucción en vivo: video continuo desde el flujo IQ.

    Selección de canal: «Escanear armónicos» sondea cada canal y llena
    la lista con su puntaje (★ mejor). Seleccionar una fila y pulsar
    «Ver en vivo en canal seleccionado» (o doble clic) sintoniza ese
    canal; con el video ya corriendo, la misma selección cambia de
    canal sin detener la sesión. Para reescanear hay que detener el
    vivo primero: el dongle está ocupado transmitiendo el flujo.
    """

    def __init__(self, master, app):
        super().__init__(master, app)
        s = app.settings
        self.sesion = None
        self._photo = None
        self._ultima_img = None
        self._tiempos_frame = []
        self.candidatos = []
        self.armonico_seleccionado = s.get("live_harmonic")
        self._scan_running = False
        self._scan_cancel = threading.Event()
        ttk.Label(self, text="Reconstrucción en vivo (video continuo)",
                  font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Modo de video:").grid(row=1, column=0, sticky="e")
        self.mode = ttk.Combobox(self, values=sorted(tr.MODOS),
                                 state="readonly", width=18)
        self.mode.set(s["mode"])
        self.mode.grid(row=1, column=1, sticky="w")
        ttk.Label(self, text="Frecuencia (MHz):").grid(row=1, column=2, sticky="e")
        self.freq = tk.DoubleVar(value=s.get("live_freq_mhz", s["freq_mhz"]))
        ttk.Entry(self, textvariable=self.freq, width=12).grid(
            row=1, column=3, sticky="w")

        ttk.Label(self, text="Ganancia (dB):").grid(row=2, column=0, sticky="e", pady=4)
        self.gain = tk.IntVar(value=s["gain"])
        ttk.Spinbox(self, from_=0, to=50, textvariable=self.gain, width=8).grid(
            row=2, column=1, sticky="w")
        ttk.Label(self, text="Cuadros/imagen:").grid(row=2, column=2, sticky="e")
        self.frames = tk.IntVar(value=s.get("live_frames", 45))
        ttk.Spinbox(self, from_=5, to=240, textvariable=self.frames, width=8).grid(
            row=2, column=3, sticky="w")

        self.auto_harmonic = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text="Buscar mejor armónico al arrancar",
                        variable=self.auto_harmonic).grid(
            row=3, column=1, sticky="w")
        self.invert = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="Invertir contraste",
                        variable=self.invert).grid(row=3, column=2, sticky="w")
        self.force_weak = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="Continuar aunque sea débil",
                        variable=self.force_weak).grid(row=3, column=3, sticky="w")

        self.btn_start = ttk.Button(self, text="▶ Iniciar en vivo",
                                    command=lambda: self.start())
        self.btn_start.grid(row=4, column=1, pady=(10, 4), sticky="w")
        self.btn_stop = ttk.Button(self, text="■ Detener", command=self.stop,
                                   state="disabled")
        self.btn_stop.grid(row=4, column=2, pady=(10, 4), sticky="w")
        self.btn_snap = ttk.Button(self, text="📸 Guardar foto",
                                   command=self.snapshot, state="disabled")
        self.btn_snap.grid(row=4, column=3, pady=(10, 4), sticky="w")

        # --- Selección de canal desde el escaneo ---
        self.btn_scan = ttk.Button(self, text="🔍 Escanear armónicos",
                                   command=self.escanear)
        self.btn_scan.grid(row=5, column=1, pady=4, sticky="w")
        self.btn_canal = ttk.Button(
            self, text="📺 Ver en vivo en canal seleccionado",
            command=self.ver_canal_seleccionado, state="disabled")
        self.btn_canal.grid(row=5, column=2, columnspan=2, pady=4, sticky="w")

        self.tree = ttk.Treeview(
            self, columns=("canal", "freq", "puntaje", "estado"),
            show="headings", height=6, selectmode="browse")
        for col, txt, width in [("canal", "Canal", 80),
                                ("freq", "Frecuencia (MHz)", 150),
                                ("puntaje", "Puntaje", 110),
                                ("estado", "Estado", 320)]:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=width)
        self.tree.grid(row=6, column=0, columnspan=4, sticky="nsew", pady=4)
        self.tree.bind("<Double-1>",
                       lambda e: self.ver_canal_seleccionado())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._refrescar_boton_canal())
        ttk.Label(self, text="Escanea, selecciona un canal de la lista y "
                             "míralo en vivo (doble clic también). Con el "
                             "video corriendo, seleccionar otro canal lo "
                             "cambia sin detener la sesión.",
                  foreground="#555", wraplength=620).grid(
            row=7, column=0, columnspan=4, sticky="w")

        self.status = ttk.Label(self, text="Detenido. Escanea los armónicos "
                                           "y selecciona un canal, o inicia "
                                           "en vivo y se sintoniza el mejor.",
                                foreground="#555", wraplength=620)
        self.status.grid(row=8, column=0, columnspan=4, sticky="w")
        self.preview = ttk.Label(self, text="(sin señal todavía)",
                                 anchor="center", relief="groove")
        self.preview.grid(row=9, column=0, columnspan=4, sticky="nsew", pady=6)
        self.rowconfigure(9, weight=1)
        self.columnconfigure(1, weight=1)

    @property
    def running(self):
        return self.sesion is not None

    def _cfg(self, canal=None):
        captura = self.app.panels.get("captura")
        return live.ConfigLive(
            mode=self.mode.get(),
            rtl_sdr_path=self.app.settings["rtl_sdr_path"],
            fs=int(captura.fs.get()) if captura else self.app.settings["fs"],
            gain=int(self.gain.get()),
            freq_mhz=float(canal.freq_mhz if canal else self.freq.get()),
            # Con canal ya escaneado se sintoniza directo, sin reescanear.
            auto_harmonic=bool(self.auto_harmonic.get()) and canal is None,
            frames=int(self.frames.get()),
            invert=bool(self.invert.get()),
            force_weak=bool(self.force_weak.get()),
            armonico_seleccionado=(None if canal is not None
                                   else self.armonico_seleccionado))

    def _dongle_ocupado(self):
        captura = self.app.panels.get("captura")
        return captura is not None and (captura.proc is not None
                                        or captura.auto_running)

    # ------------------------------------------------------ escaneo
    def escanear(self):
        if self._scan_running:
            return
        if self.sesion is not None:
            messagebox.showwarning(
                "En vivo", "El video está corriendo y el dongle está "
                           "ocupado. Selecciona otro canal de la lista "
                           "para cambiar sin detener, o detén el vivo "
                           "para reescanear.")
            return
        if self._dongle_ocupado():
            messagebox.showwarning(
                "En vivo", "Hay una captura en curso usando el dongle; "
                           "detenla primero.")
            return
        try:
            cfg = self._cfg()
        except Exception as exc:  # noqa: BLE001 - formulario
            messagebox.showerror("En vivo", str(exc))
            return
        self._scan_running = True
        self._scan_cancel = threading.Event()
        self.btn_scan.config(state="disabled")
        self.btn_start.config(state="disabled")
        self.status.config(text="Escaneando canales: detectando dongle y "
                                "sondeando cada armónico…")

        def trabajo():
            try:
                _, _, candidatos = live.escanear_canales(
                    cfg, log=lambda m: self.app.queue.put(("live_status", m)),
                    cancel=self._scan_cancel)
                self.app.queue.put(("live_scan", (candidatos, None)))
            except Exception as exc:  # noqa: BLE001 - se reporta a la GUI
                self.app.queue.put(("live_scan_error", str(exc)))

        threading.Thread(target=trabajo, daemon=True).start()

    def on_scan(self, payload):
        candidatos, freq_actual = payload
        self._scan_running = False
        self.candidatos = list(candidatos)
        mejor = live.mejor_candidato(self.candidatos)
        for item in self.tree.get_children():
            self.tree.delete(item)
        seleccionar = None
        for cand in live.ordenar_candidatos(self.candidatos):
            if cand.puntaje_db is None:
                puntaje, estado = "—", f"error: {cand.error or 'sin datos'}"
            else:
                puntaje = f"{cand.puntaje_db:.1f} dB"
                partes = []
                if mejor is not None and cand.armonico == mejor.armonico:
                    partes.append("★ mejor")
                if (freq_actual is not None
                        and abs(cand.freq_mhz - freq_actual) < 0.01):
                    partes.append("● en vivo")
                    seleccionar = cand
                if cand.puntaje_db < auto.UMBRAL_SENAL_DB:
                    partes.append("débil")
                if cand.nota:
                    partes.append(cand.nota)
                estado = " · ".join(partes)
            iid = self.tree.insert(
                "", "end", iid=f"x{cand.armonico}",
                values=(f"x{cand.armonico}", f"{cand.freq_mhz:.2f}",
                        puntaje, estado))
            if seleccionar is None and mejor is not None \
                    and cand.armonico == mejor.armonico:
                seleccionar = cand
        if seleccionar is not None:
            self.tree.selection_set(f"x{seleccionar.armonico}")
            self.tree.see(f"x{seleccionar.armonico}")
        if self.sesion is None:
            self.btn_scan.config(state="normal")
            self.btn_start.config(state="normal")
            if mejor is not None:
                self.status.config(
                    text=f"Escaneo listo: mejor canal x{mejor.armonico} · "
                         f"{mejor.freq_mhz:.2f} MHz ({mejor.puntaje_db:.1f} dB). "
                         "Selecciona un canal y pulsa «Ver en vivo en canal "
                         "seleccionado» (o doble clic).")
        self._refrescar_boton_canal()

    def on_scan_error(self, msg):
        self._scan_running = False
        self.btn_scan.config(state="normal")
        if self.sesion is None:
            self.btn_start.config(state="normal")
        self.status.config(text=f"Escaneo detenido: {msg}")
        self.log(f"Escaneo de canales detenido: {msg}")

    def _candidato_seleccionado(self):
        sel = self.tree.selection()
        if not sel:
            return None
        armonico = int(sel[0][1:])  # iid "xN"
        return next((c for c in self.candidatos
                     if c.armonico == armonico), None)

    def _refrescar_boton_canal(self):
        cand = self._candidato_seleccionado()
        ok = cand is not None and cand.puntaje_db is not None
        self.btn_canal.config(state="normal" if ok else "disabled")

    def ver_canal_seleccionado(self):
        cand = self._candidato_seleccionado()
        if cand is None:
            messagebox.showinfo("En vivo", "Escanea primero y selecciona "
                                           "un canal de la lista.")
            return
        if cand.puntaje_db is None:
            messagebox.showwarning(
                "En vivo", f"El canal x{cand.armonico} no se pudo sondear: "
                           f"{cand.error or 'sin datos'}. Elige otro canal.")
            return
        self.armonico_seleccionado = cand.armonico
        self.freq.set(round(cand.freq_mhz, 2))
        if self.sesion is not None:
            # Video corriendo: cambiar de canal sin detener la sesión.
            if self.sesion.cambiar_canal(cand.freq_mhz, cand.armonico):
                self.log(f"Cambiando al canal x{cand.armonico} · "
                         f"{cand.freq_mhz:.2f} MHz ({cand.puntaje_db:.1f} dB) "
                         "sin detener el vivo.")
            else:
                self.status.config(
                    text="La sesión aún está arrancando; espera a que el "
                         "video corra y vuelve a seleccionar el canal.")
            return
        self.start(canal=cand)

    # ------------------------------------------------------ en vivo
    def start(self, canal=None):
        if self.sesion is not None or self._scan_running:
            return
        if self._dongle_ocupado():
            messagebox.showwarning(
                "En vivo", "Hay una captura en curso usando el dongle; "
                           "detenla primero.")
            return
        try:
            cfg = self._cfg(canal)
        except Exception as exc:  # noqa: BLE001 - formulario
            messagebox.showerror("En vivo", str(exc))
            return
        self._tiempos_frame = []
        self.sesion = live.SesionLive(
            cfg,
            on_frame=lambda img, stats: self.app.queue.put(
                ("live_frame", (img, stats))),
            on_status=lambda m: self.app.queue.put(("live_status", m)),
            on_error=lambda m: self.app.queue.put(("live_error", m)),
            on_scan=lambda cands, freq: self.app.queue.put(
                ("live_scan", (cands, freq))))
        if canal is not None:
            self.sesion.armonico_actual = canal.armonico
            self.sesion.candidatos = list(self.candidatos)
        self.btn_start.config(state="disabled")
        self.btn_scan.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.status.config(text="Arrancando…")
        self.sesion.start()

    def stop(self):
        self._scan_cancel.set()
        if self.sesion is not None:
            self.sesion.stop()
            self.sesion = None
        self.btn_start.config(state="normal")
        self.btn_scan.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.status.config(text="Detenido. La lista de canales queda para "
                                "seleccionar otro o reescanear.")

    def on_status(self, msg):
        self.status.config(text=msg)
        self.log(msg)

    def on_error(self, msg):
        self.stop()
        self.status.config(text=f"En vivo detenido: {msg}")
        self.log(f"En vivo detenido: {msg}")

    def show_frame(self, payload):
        from PIL import Image, ImageTk
        img, stats = payload
        self._ultima_img = img
        ahora = time.time()
        self._tiempos_frame = [t for t in self._tiempos_frame
                               if ahora - t < 5] + [ahora]
        fps = len(self._tiempos_frame) / 5.0
        im = Image.fromarray(img, mode="L")
        escala = max(1, 720 // max(1, im.width))
        im = im.resize((im.width * escala, 460), Image.NEAREST)
        self._photo = ImageTk.PhotoImage(im)
        self.preview.config(image=self._photo, text="")
        self.btn_snap.config(state="normal")
        canal = (f"x{stats['armonico']} · " if stats.get("armonico")
                 else "")
        self.status.config(
            text=f"● EN VIVO canal {canal}{stats.get('freq_mhz', 0):.2f} MHz · "
                 f"{fps:.1f} imágenes/s · {stats['cuadros']} cuadros · "
                 f"~{stats['ancho_efectivo']} px efectivos · "
                 f"imagen {stats['imagen']}")

    def snapshot(self):
        if self._ultima_img is None:
            return
        from PIL import Image
        carpeta = self.app.settings["output_dir"]
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(
            carpeta, time.strftime("tempest-live-%Y%m%d-%H%M%S.png"))
        Image.fromarray(self._ultima_img, mode="L").save(ruta)
        self.log(f"Foto del en vivo guardada: {ruta}")
        self.status.config(text=f"Foto guardada: {ruta}")


class ReconPanel(PanelBase):
    def __init__(self, master, app):
        super().__init__(master, app)
        s = app.settings
        ttk.Label(self, text="Reconstrucción de imagen", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Archivo IQ:").grid(row=1, column=0, sticky="e")
        self.iq = tk.StringVar(value=os.path.join(s["output_dir"], "captura.iq"))
        ttk.Entry(self, textvariable=self.iq, width=46).grid(row=1, column=1, columnspan=2, sticky="we")
        ttk.Button(self, text="Examinar…", command=self.pick_iq).grid(row=1, column=3)

        ttk.Label(self, text="Modo de video:").grid(row=2, column=0, sticky="e", pady=4)
        self.mode = ttk.Combobox(self, values=sorted(tr.MODOS), state="readonly", width=18)
        self.mode.set(s["mode"])
        self.mode.grid(row=2, column=1, sticky="w")

        ttk.Label(self, text="Cuadros a promediar:").grid(row=2, column=2, sticky="e")
        self.frames = tk.IntVar(value=120)
        ttk.Spinbox(self, from_=1, to=600, textvariable=self.frames, width=8).grid(
            row=2, column=3, sticky="w")

        ttk.Label(self, text="Muestreo (Hz):").grid(row=3, column=0, sticky="e", pady=4)
        self.fs = tk.IntVar(value=s["fs"])
        ttk.Entry(self, textvariable=self.fs, width=14).grid(row=3, column=1, sticky="w")
        self.invert = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="Invertir contraste", variable=self.invert).grid(
            row=3, column=2, sticky="w")

        ttk.Label(self, text="Imagen de salida:").grid(row=4, column=0, sticky="e", pady=4)
        self.out = tk.StringVar(value=os.path.join(s["output_dir"], "pantalla.png"))
        ttk.Entry(self, textvariable=self.out, width=46).grid(row=4, column=1, columnspan=2, sticky="we")
        ttk.Button(self, text="Examinar…", command=self.pick_out).grid(row=4, column=3)

        self.btn = ttk.Button(self, text="▶ Reconstruir", command=self.run)
        self.btn.grid(row=5, column=1, pady=10, sticky="w")

        self.preview = ttk.Label(self, text="(sin imagen todavía)", anchor="center",
                                 relief="groove")
        self.preview.grid(row=6, column=0, columnspan=4, sticky="nsew", pady=6)
        self.rowconfigure(6, weight=1)
        self.columnconfigure(1, weight=1)
        self._photo = None

    def set_iq(self, ruta):
        self.iq.set(ruta)

    def pick_iq(self):
        ruta = filedialog.askopenfilename(title="Captura IQ",
                                          filetypes=[("IQ crudo", "*.iq"), ("Todos", "*.*")])
        if ruta:
            self.iq.set(ruta)

    def pick_out(self):
        ruta = filedialog.asksaveasfilename(title="Imagen de salida", defaultextension=".png",
                                            filetypes=[("PNG", "*.png")])
        if ruta:
            self.out.set(ruta)

    def run(self):
        ruta = self.iq.get()
        if not os.path.isfile(ruta):
            messagebox.showerror("Reconstrucción", f"No existe el archivo IQ:\n{ruta}")
            return
        self.btn.config(state="disabled")
        self.log(f"Reconstruyendo {ruta} en modo {self.mode.get()}…")
        # Los valores Tk se leen aquí, en el hilo principal: no son thread-safe.
        args = (ruta, float(self.fs.get()), self.mode.get(),
                self.frames.get(), self.out.get(), self.invert.get())
        threading.Thread(target=self._work, args=args, daemon=True).start()

    def _work(self, ruta, fs, mode, frames, out, invert):
        try:
            iq = tr.cargar_iq(ruta)
            senal = tr.demodular_am(iq)
            img, spl, cuadros = tr.reconstruir(
                senal, fs, tr.MODOS[mode], cuadros_max=frames)
            tr.guardar_png(img, out, invertir=invert)
            self.app.queue.put(("log", f"Listo: {cuadros} cuadros, {spl:.2f} muestras/línea, "
                                       f"~{img.shape[1]} px horizontales efectivos."))
            self.app.queue.put(("preview", ("recon", out)))
        except Exception as exc:  # noqa: BLE001 - se reporta al usuario
            self.app.queue.put(("log", f"Error en reconstrucción: {exc}"))
        finally:
            self.app.queue.put(("recon_done", None))

    def show_preview(self, ruta):
        from PIL import Image, ImageTk
        im = Image.open(ruta)
        im.thumbnail((720, 460))
        self._photo = ImageTk.PhotoImage(im)
        self.preview.config(image=self._photo, text="")


class SinteticoPanel(PanelBase):
    def __init__(self, master, app):
        super().__init__(master, app)
        ttk.Label(self, text="Prueba sintética (sin hardware)", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))
        ttk.Label(self, text="Genera una emanación simulada con ruido y error de reloj, "
                             "y la reconstruye. Sirve para validar el flujo completo.",
                  wraplength=560, foreground="#555").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=4)

        ttk.Label(self, text="Modo de video:").grid(row=2, column=0, sticky="e", pady=6)
        self.mode = ttk.Combobox(self, values=sorted(tr.MODOS), state="readonly", width=18)
        self.mode.set(app.settings["mode"])
        self.mode.grid(row=2, column=1, sticky="w")

        ttk.Label(self, text="SNR (dB):").grid(row=2, column=2, sticky="e")
        self.snr = tk.DoubleVar(value=18)
        ttk.Spinbox(self, from_=0, to=60, textvariable=self.snr, width=8).grid(
            row=2, column=3, sticky="w")

        self.btn = ttk.Button(self, text="▶ Generar y reconstruir", command=self.run)
        self.btn.grid(row=3, column=1, pady=10, sticky="w")

        self.preview = ttk.Label(self, text="(sin imagen todavía)", anchor="center",
                                 relief="groove")
        self.preview.grid(row=4, column=0, columnspan=4, sticky="nsew", pady=6)
        self.rowconfigure(4, weight=1)
        self.columnconfigure(1, weight=1)
        self._photo = None

    def run(self):
        self.btn.config(state="disabled")
        self.log("Generando emanación sintética y reconstruyendo…")
        args = (self.mode.get(), self.snr.get())
        threading.Thread(target=self._work, args=args, daemon=True).start()

    def _work(self, mode, snr):
        try:
            out_dir = self.app.settings["output_dir"]
            modo = tr.MODOS[mode]
            crudo, _ = tr.generar_sintetico(modo, fs=float(self.app.settings["fs"]),
                                            snr_db=snr)
            iq_path = os.path.join(out_dir, "sintetico.iq")
            png_path = os.path.join(out_dir, "prueba.png")
            crudo.tofile(iq_path)
            iq = tr.cargar_iq(iq_path)
            senal = tr.demodular_am(iq)
            img, spl, cuadros = tr.reconstruir(
                senal, float(self.app.settings["fs"]), modo, cuadros_max=120)
            tr.guardar_png(img, png_path)
            self.app.queue.put(("log", f"Prueba sintética lista: {cuadros} cuadros, "
                                       f"{spl:.2f} muestras/línea → {png_path}"))
            self.app.queue.put(("preview", ("sintetico", png_path)))
        except Exception as exc:  # noqa: BLE001
            self.app.queue.put(("log", f"Error en prueba sintética: {exc}"))
        finally:
            self.app.queue.put(("sintetico_done", None))

    def show_preview(self, ruta):
        from PIL import Image, ImageTk
        im = Image.open(ruta)
        im.thumbnail((720, 460))
        self._photo = ImageTk.PhotoImage(im)
        self.preview.config(image=self._photo, text="")


class AdminPanel(PanelBase):
    def __init__(self, master, app):
        super().__init__(master, app)
        s = app.settings
        ttk.Label(self, text="Administración", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Ruta de rtl_sdr:").grid(row=1, column=0, sticky="e")
        self.rtl_path = tk.StringVar(value=s["rtl_sdr_path"])
        ttk.Entry(self, textvariable=self.rtl_path, width=42).grid(row=1, column=1, sticky="we")
        ttk.Button(self, text="Examinar…", command=self.pick_rtl).grid(row=1, column=2)

        ttk.Label(self, text="Carpeta de salida:").grid(row=2, column=0, sticky="e", pady=4)
        self.out_dir = tk.StringVar(value=s["output_dir"])
        ttk.Entry(self, textvariable=self.out_dir, width=42).grid(row=2, column=1, sticky="we")
        ttk.Button(self, text="Examinar…", command=self.pick_dir).grid(row=2, column=2)

        ttk.Label(self, text="Muestreo por defecto (Hz):").grid(row=3, column=0, sticky="e", pady=4)
        self.fs = tk.IntVar(value=s["fs"])
        ttk.Entry(self, textvariable=self.fs, width=14).grid(row=3, column=1, sticky="w")

        ttk.Label(self, text="Ganancia por defecto (dB):").grid(row=4, column=0, sticky="e", pady=4)
        self.gain = tk.IntVar(value=s["gain"])
        ttk.Spinbox(self, from_=0, to=50, textvariable=self.gain, width=8).grid(
            row=4, column=1, sticky="w")

        ttk.Button(self, text="Guardar ajustes", command=self.save).grid(
            row=5, column=1, pady=10, sticky="w")
        ttk.Button(self, text="Verificar dependencias y dispositivo",
                   command=self.diagnose).grid(row=5, column=2, pady=10, sticky="w")

        self.report = tk.Text(self, height=12, wrap="word")
        self.report.grid(row=6, column=0, columnspan=3, sticky="nsew", pady=6)
        self.report.insert("1.0",
            "Límites honestos: con 2.4 MSps la resolución horizontal efectiva a "
            "1080p60 es ~31 px (texto grande sí, texto normal no). Distancia de "
            "metros, imagen quieta durante la captura. Uso previsto: medir las "
            "emanaciones de tu propio equipo.")
        self.report.config(state="disabled")
        self.rowconfigure(6, weight=1)
        self.columnconfigure(1, weight=1)

    def pick_rtl(self):
        ruta = filedialog.askopenfilename(title="Binario rtl_sdr")
        if ruta:
            self.rtl_path.set(ruta)

    def pick_dir(self):
        ruta = filedialog.askdirectory(title="Carpeta de salida")
        if ruta:
            self.out_dir.set(ruta)

    def save(self):
        s = self.app.settings
        s["rtl_sdr_path"] = self.rtl_path.get()
        s["output_dir"] = self.out_dir.get()
        s["fs"] = self.fs.get()
        s["gain"] = self.gain.get()
        save_settings(s)
        self.app.panels["captura"].check_tool()
        self.log("Ajustes guardados en settings.json.")

    def diagnose(self):
        lineas = []
        lineas.append(f"Python {sys.version.split()[0]}")
        for mod in ("tkinter", "numpy", "PIL"):
            try:
                __import__(mod)
                lineas.append(f"  {mod}: OK")
            except ImportError:
                lineas.append(f"  {mod}: FALTA (pip install {mod.lower()})")
        path = self.rtl_path.get()
        encontrado = shutil.which(path) or (path if os.path.isfile(path) else None)
        lineas.append(f"rtl_sdr: {encontrado or 'NO encontrado'}")
        if encontrado:
            try:
                r = subprocess.run([encontrado, "-t"], capture_output=True,
                                   text=True, timeout=10)
                salida = (r.stdout + r.stderr).strip().splitlines()
                lineas.append("rtl_sdr -t (dispositivo):")
                lineas.extend("  " + l for l in salida[:8])
            except (OSError, subprocess.TimeoutExpired) as exc:
                lineas.append(f"  no se pudo probar el dispositivo: {exc}")
        self.report.config(state="normal")
        self.report.delete("1.0", "end")
        self.report.insert("1.0", "\n".join(lineas))
        self.report.config(state="disabled")
        self.log("Diagnóstico completado (panel Administración).")


def list_serial_ports():
    """Puertos serie candidatos en Linux (Ubuntu) y macOS, sin dependencias."""
    ports = []
    for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*", "/dev/cu.usbserial*",
                    "/dev/cu.usbmodem*", "/dev/cu.SLAB*"):
        ports.extend(sorted(glob.glob(pattern)))
    return ports


class MarauderPanel(PanelBase):
    """Monitor serial para la NodeMCU-32S con ESP32 Marauder.

    Solo biblioteca estándar: en Linux/macOS abre el puerto con termios en
    modo raw. Botones predefinidos de detección defensiva; la caja de
    comando libre queda para el resto de la CLI de tu propia placa.
    """

    # (etiqueta, comando) — detección pasiva / inventario, sin ataques.
    PRESETS = [
        ("Escanear APs", "scanap"),
        ("Listar APs", "list -a"),
        ("Detener escaneo", "stopscan"),
        ("Detectar deauth", "sniffdeauth"),
        ("Detectar ESP cercanos", "sniffesp"),
        ("Escanear BLE", "blescan"),
        ("Ayuda", "help"),
    ]

    def __init__(self, master, app):
        super().__init__(master, app)
        s = app.settings
        self.fd = None
        self.reader = None
        self._stop = threading.Event()

        ttk.Label(self, text="Marauder · NodeMCU-32S (ESP32)",
                  font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Puerto:").grid(row=1, column=0, sticky="e")
        self.port = ttk.Combobox(self, width=24)
        self.port.grid(row=1, column=1, sticky="w")
        ttk.Button(self, text="↻ Puertos", command=self.refresh_ports).grid(
            row=1, column=2, sticky="w")
        ttk.Label(self, text="Baudios:").grid(row=1, column=3, sticky="e")
        self.baud = ttk.Combobox(
            self, values=[9600, 57600, 115200, 230400], width=10)
        self.baud.set(str(s.get("marauder_baud", 115200)))
        self.baud.grid(row=1, column=4, sticky="w")
        self.btn_conn = ttk.Button(self, text="Conectar", command=self.toggle)
        self.btn_conn.grid(row=1, column=5, sticky="w", padx=6)

        self.status = ttk.Label(self, text="Sin conexión.", foreground="#555")
        self.status.grid(row=2, column=0, columnspan=6, sticky="w", pady=4)

        presets = ttk.LabelFrame(self, text="Detección (pasiva)", padding=6)
        presets.grid(row=3, column=0, columnspan=6, sticky="we", pady=4)
        for i, (label, cmd) in enumerate(self.PRESETS):
            ttk.Button(presets, text=label,
                       command=lambda c=cmd: self.send(c)).grid(
                row=0, column=i, padx=2, sticky="we")
        ttk.Label(presets, text="Canal:").grid(row=1, column=0, sticky="e", pady=6)
        self.channel = tk.IntVar(value=6)
        ttk.Spinbox(presets, from_=1, to=14, textvariable=self.channel,
                    width=5).grid(row=1, column=1, sticky="w")
        ttk.Button(presets, text="Actividad del canal (packetcount)",
                   command=self.packetcount).grid(
            row=1, column=2, columnspan=3, sticky="w")
        ttk.Label(presets, text="Compara 1, 6 y 11: el canal con menos "
                                "paquetes/s es el más libre.",
                  foreground="#555").grid(row=1, column=5, columnspan=2, sticky="w")

        self.term = tk.Text(self, height=18, wrap="word", state="disabled",
                            font=("monospace", 10))
        self.term.grid(row=4, column=0, columnspan=6, sticky="nsew", pady=6)

        ttk.Label(self, text="Comando:").grid(row=5, column=0, sticky="e")
        self.cmd = tk.StringVar()
        entry = ttk.Entry(self, textvariable=self.cmd, width=44)
        entry.grid(row=5, column=1, columnspan=3, sticky="we")
        entry.bind("<Return>", lambda e: self.send_entry())
        ttk.Button(self, text="Enviar", command=self.send_entry).grid(
            row=5, column=4, sticky="w")
        ttk.Button(self, text="Guardar registro…", command=self.save_log).grid(
            row=5, column=5, sticky="w")
        ttk.Button(self, text="Limpiar", command=self.clear).grid(
            row=6, column=4, sticky="w", pady=4)
        ttk.Label(self, text="Uso previsto: auditar tu propia red. En Ubuntu, "
                             "si el puerto no abre, agrega tu usuario al grupo "
                             "dialout y vuelve a iniciar sesión.",
                  wraplength=640, foreground="#555").grid(
            row=6, column=0, columnspan=4, sticky="w", pady=4)

        self.rowconfigure(4, weight=1)
        self.columnconfigure(1, weight=1)
        self.refresh_ports(prefer=s.get("marauder_port", ""))

    # -- puerto ---------------------------------------------------------
    def refresh_ports(self, prefer=""):
        ports = list_serial_ports()
        self.port["values"] = ports
        if prefer and prefer in ports:
            self.port.set(prefer)
        elif ports:
            self.port.set(ports[0])
        elif prefer:
            self.port.set(prefer)
        self.log(f"Puertos serie detectados: {', '.join(ports) or 'ninguno'}.")

    def toggle(self):
        if self.fd is None:
            self.connect()
        else:
            self.disconnect()

    def connect(self):
        port = self.port.get().strip()
        if not port:
            messagebox.showinfo("Marauder", "Elige o escribe un puerto, "
                                            "por ejemplo /dev/ttyUSB0.")
            return
        try:
            baud = int(self.baud.get())
        except ValueError:
            messagebox.showerror("Marauder", "Baudios no válidos.")
            return
        try:
            import termios
            fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            attrs = termios.tcgetattr(fd)
            speed = getattr(termios, f"B{baud}", None)
            if speed is None:
                raise ValueError(f"velocidad no soportada: {baud}")
            attrs[0] = 0                       # iflag: raw
            attrs[1] = 0                       # oflag: raw
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0                       # lflag: raw, sin eco
            attrs[4] = speed                   # ispeed
            attrs[5] = speed                   # ospeed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 1        # lectura con timeout 0.1 s
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except (OSError, ValueError, ImportError) as exc:
            messagebox.showerror(
                "Marauder",
                f"No se pudo abrir {port}:\n{exc}\n\n"
                "En Ubuntu suele ser permisos: "
                "sudo usermod -aG dialout $USER y reinicia sesión.")
            return
        self.fd = fd
        self._stop.clear()
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()
        self.btn_conn.config(text="Desconectar")
        self.status.config(text=f"Conectado a {port} a {baud} baudios.")
        self.app.settings["marauder_port"] = port
        self.app.settings["marauder_baud"] = baud
        save_settings(self.app.settings)
        self.log(f"Marauder conectado en {port}. Envía «help» para la CLI.")

    def disconnect(self):
        self._stop.set()
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.btn_conn.config(text="Conectar")
        self.status.config(text="Sin conexión.")
        self.log("Marauder desconectado.")

    def _read_loop(self):
        import select
        while not self._stop.is_set() and self.fd is not None:
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.2)
                if not ready:
                    continue
                data = os.read(self.fd, 4096)
            except OSError as exc:
                self.app.queue.put(("marauder_rx",
                                    f"\n[error de lectura: {exc}]\n"))
                break
            if data:
                self.app.queue.put(
                    ("marauder_rx", data.decode("utf-8", "replace")))

    # -- comandos -------------------------------------------------------
    def send(self, cmd):
        if self.fd is None:
            messagebox.showinfo("Marauder", "Primero conecta la placa.")
            return
        try:
            os.write(self.fd, (cmd.strip() + "\n").encode())
        except OSError as exc:
            messagebox.showerror("Marauder", f"No se pudo enviar: {exc}")
            return
        self.append(f"> {cmd.strip()}\n")
        self.log(f"Marauder ← {cmd.strip()}")

    def send_entry(self):
        cmd = self.cmd.get().strip()
        if cmd:
            self.send(cmd)
            self.cmd.set("")

    def packetcount(self):
        ch = self.channel.get()
        self.send(f"channel {ch}")
        self.after(300, lambda: self.send("packetcount"))

    # -- terminal -------------------------------------------------------
    def append(self, text):
        self.term.config(state="normal")
        self.term.insert("end", text)
        self.term.see("end")
        self.term.config(state="disabled")

    def clear(self):
        self.term.config(state="normal")
        self.term.delete("1.0", "end")
        self.term.config(state="disabled")

    def save_log(self):
        ruta = filedialog.asksaveasfilename(
            title="Guardar registro Marauder", defaultextension=".log",
            initialfile="marauder.log",
            filetypes=[("Registro", "*.log"), ("Texto", "*.txt")])
        if not ruta:
            return
        with open(ruta, "w", encoding="utf-8") as fh:
            fh.write(self.term.get("1.0", "end"))
        self.log(f"Registro Marauder guardado en {ruta}.")


class YagiPanel(PanelBase):
    """Calculadora de antena Yagi y estimador de alcance."""

    def __init__(self, master, app):
        super().__init__(master, app)
        ttk.Label(self, text="Calculadora Yagi y alcance", font=("", 13, "bold")).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 10))

        ttk.Label(self, text="Frecuencia (MHz):").grid(row=1, column=0, sticky="e")
        self.freq = tk.DoubleVar(value=app.settings.get("freq_mhz", 445.5))
        ttk.Entry(self, textvariable=self.freq, width=11).grid(row=1, column=1, sticky="w")
        ttk.Label(self, text="Elementos:").grid(row=1, column=2, sticky="e")
        self.elementos = tk.IntVar(value=15)
        ttk.Spinbox(self, from_=3, to=21, textvariable=self.elementos, width=6,
                    command=self.calculate).grid(row=1, column=3, sticky="w")
        ttk.Button(self, text="Calcular", command=self.calculate).grid(row=1, column=4)
        ttk.Button(self, text="Exportar tabla…", command=self.export).grid(row=1, column=5)

        self.resumen = ttk.Label(self, font=("", 11, "bold"))
        self.resumen.grid(row=2, column=0, columnspan=6, sticky="w", pady=6)

        self.tree = ttk.Treeview(self, columns=("el", "lon", "pos"),
                                 show="headings", height=13)
        for col, txt, width in [("el", "Elemento", 150), ("lon", "Longitud (cm)", 150),
                                ("pos", "Posición desde reflector (cm)", 230)]:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=width)
        self.tree.grid(row=3, column=0, columnspan=6, sticky="nsew", pady=4)

        ttk.Separator(self, orient="horizontal").grid(
            row=4, column=0, columnspan=6, sticky="we", pady=8)
        ttk.Label(self, text="Estimador de alcance", font=("", 11, "bold")).grid(
            row=5, column=0, columnspan=6, sticky="w")

        ttk.Label(self, text="Distancia base con telescópica (m):").grid(
            row=6, column=0, columnspan=2, sticky="e", pady=3)
        self.base = tk.DoubleVar(value=2.0)
        ttk.Entry(self, textvariable=self.base, width=8).grid(row=6, column=2, sticky="w")
        self.lna = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text="LNA en la antena (+6 dB)",
                        variable=self.lna, command=self.calculate).grid(
            row=6, column=3, columnspan=2, sticky="w")

        ttk.Label(self, text="Cuadros promediados:").grid(
            row=7, column=0, columnspan=2, sticky="e", pady=3)
        self.cuadros = tk.IntVar(value=600)
        ttk.Spinbox(self, from_=30, to=3600, increment=30, textvariable=self.cuadros,
                    width=8, command=self.calculate).grid(row=7, column=2, sticky="w")
        ttk.Label(self, text="Paredes intermedias:").grid(row=7, column=3, sticky="e")
        self.paredes = tk.IntVar(value=0)
        ttk.Spinbox(self, from_=0, to=6, textvariable=self.paredes, width=6,
                    command=self.calculate).grid(row=7, column=4, sticky="w")

        self.alcance = ttk.Label(self, font=("", 11, "bold"), foreground="#14532d")
        self.alcance.grid(row=8, column=0, columnspan=6, sticky="w", pady=6)
        ttk.Label(self, text="Varilla de aluminio 6–8 mm; dipolo partido ~73 Ω con choke de "
                             "ferrita. Prueba polarización horizontal y vertical. "
                             "Estimación en espacio libre: cada pared resta 5–15 dB en UHF.",
                  wraplength=640, foreground="#555").grid(
            row=9, column=0, columnspan=6, sticky="w")
        self.rowconfigure(3, weight=1)
        self.columnconfigure(5, weight=1)
        self.tabla = []
        self.calculate()

    def calculate(self):
        try:
            tabla, ganancia, mastil, haz = yagi.disenar_yagi(
                self.freq.get(), self.elementos.get())
        except (ValueError, tk.TclError) as exc:
            self.resumen.config(text=f"Datos no válidos: {exc}")
            return
        self.tabla = tabla
        self.ganancia = ganancia
        for item in self.tree.get_children():
            self.tree.delete(item)
        for nombre, longitud, posicion in tabla:
            self.tree.insert("", "end", values=(nombre, f"{longitud:.1f}", f"{posicion:.1f}"))
        self.resumen.config(
            text=f"Ganancia estimada {ganancia:.1f} dBi · mástil {mastil:.0f} cm · "
                 f"ancho de haz ~{haz:.0f}°")
        alcance, db = yagi.estimar_alcance(
            self.base.get(), ganancia, lna=self.lna.get(),
            cuadros=self.cuadros.get(), paredes=self.paredes.get())
        self.alcance.config(
            text=f"Alcance estimado: {alcance:.0f} m  (+{db:.0f} dB frente a la línea base)")

    def export(self):
        ruta = filedialog.asksaveasfilename(
            title="Exportar tabla de cortes", defaultextension=".txt",
            filetypes=[("Texto", "*.txt")])
        if not ruta:
            return
        lineas = [f"Yagi {self.elementos.get()} elementos para {self.freq.get()} MHz",
                  self.resumen.cget("text"), "",
                  f"{'Elemento':<16}{'Longitud (cm)':>14}{'Posición (cm)':>15}"]
        for nombre, longitud, posicion in self.tabla:
            lineas.append(f"{nombre:<16}{longitud:>14.1f}{posicion:>15.1f}")
        lineas += ["", self.alcance.cget("text")]
        with open(ruta, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lineas) + "\n")
        self.log(f"Tabla Yagi exportada a {ruta}")



class TempestPanel(tk.Tk):
    MODULES = [
        ("captura", "📡  Captura", CapturaPanel),
        ("live", "📺  En vivo", LivePanel),
        ("armonicos", "🎚  Armónicos", ArmonicosPanel),
        ("yagi", "📐  Calculadora Yagi", YagiPanel),
        ("recon", "🖼  Reconstrucción", ReconPanel),
        ("sintetico", "🧪  Prueba sintética", SinteticoPanel),
        ("marauder", "🛰  Marauder ESP32", MarauderPanel),
        ("admin", "⚙  Administración", AdminPanel),
    ]

    def __init__(self):
        super().__init__()
        self.title("TempestSDR · Panel RTL-SDR (RTL2832U)")
        self.geometry("980x780")
        self.settings = load_settings()
        self.queue = queue.Queue()
        self.panels = {}
        self.buttons = {}

        sidebar = ttk.Frame(self, padding=8)
        sidebar.pack(side="left", fill="y")
        ttk.Label(sidebar, text="Módulos", font=("", 11, "bold")).pack(anchor="w", pady=4)
        for key, label, _ in self.MODULES:
            btn = ttk.Button(sidebar, text=label, width=24,
                             command=lambda k=key: self.show_panel(k))
            btn.pack(fill="x", pady=2)
            self.buttons[key] = btn

        right = ttk.Frame(self)
        right.pack(side="left", fill="both", expand=True)
        self.content = ttk.Frame(right)
        self.content.pack(fill="both", expand=True)

        log_frame = ttk.LabelFrame(right, text="Registro", padding=4)
        log_frame.pack(fill="x", padx=6, pady=6)
        self.log_text = tk.Text(log_frame, height=6, wrap="word", state="disabled")
        self.log_text.pack(fill="x")

        for key, _, cls in self.MODULES:
            panel = cls(self.content, self)
            panel.pack(fill="both", expand=True)
            panel.pack_forget()
            self.panels[key] = panel

        self.show_panel("captura")
        self.log("Panel listo. Flujo: Armónicos → Captura → Reconstrucción. "
                 "Sin hardware, prueba el módulo Prueba sintética.")
        self.after(100, self._drain_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def show_panel(self, key):
        for k, panel in self.panels.items():
            if k == key:
                panel.pack(fill="both", expand=True)
            else:
                panel.pack_forget()
        for k, btn in self.buttons.items():
            btn.config(state="disabled" if k == key else "normal")

    def log(self, msg):
        if not msg:
            return
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _drain_queue(self):
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "capture_done":
                    self.panels["captura"].on_done(payload)
                elif kind == "dongle_status":
                    self.panels["captura"].on_dongle_status(payload)
                elif kind == "auto_progress":
                    self.panels["captura"].on_auto_progress(payload)
                elif kind == "auto_done":
                    self.panels["captura"].on_auto_done(payload)
                elif kind == "live_frame":
                    self.panels["live"].show_frame(payload)
                elif kind == "live_status":
                    self.panels["live"].on_status(payload)
                elif kind == "live_error":
                    self.panels["live"].on_error(payload)
                elif kind == "live_scan":
                    self.panels["live"].on_scan(payload)
                elif kind == "live_scan_error":
                    self.panels["live"].on_scan_error(payload)
                elif kind == "preview":
                    panel_key, ruta = payload
                    self.panels[panel_key].show_preview(ruta)
                elif kind == "recon_done":
                    self.panels["recon"].btn.config(state="normal")
                elif kind == "sintetico_done":
                    self.panels["sintetico"].btn.config(state="normal")
                elif kind == "marauder_rx":
                    self.panels["marauder"].append(payload)
        except queue.Empty:
            pass
        self.after(100, self._drain_queue)

    def _on_close(self):
        self.panels["captura"].auto_cancel.set()
        self.panels["live"].stop()
        self.panels["marauder"].disconnect()
        s = self.settings
        cap = self.panels["captura"]
        s["mode"] = cap.mode.get()
        s["freq_mhz"] = cap.freq.get()
        s["duration_s"] = cap.duration.get()
        s["auto_probe_seconds"] = cap.auto_probe.get()
        s["auto_max_harmonics"] = cap.auto_max.get()
        s["auto_reconstruct"] = cap.auto_recon.get()
        s["auto_keep_probes"] = cap.auto_keep.get()
        s["auto_force_weak"] = cap.auto_force.get()
        s["live_frames"] = self.panels["live"].frames.get()
        s["live_freq_mhz"] = self.panels["live"].freq.get()
        s["live_harmonic"] = self.panels["live"].armonico_seleccionado
        save_settings(s)
        self.destroy()


if __name__ == "__main__":
    TempestPanel().mainloop()
