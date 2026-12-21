#!/usr/bin/env python3
"""Pruebas del en vivo continuo sin hardware."""
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempest_live as live
import tempest_recon as tr

MODE = "1920x1080@60"
FS = 2_400_000


class TestMotorLive(unittest.TestCase):
    def test_flujo_continuo_produce_imagenes(self):
        motor = live.MotorLive(MODE, FS, frames=30, window_seconds=1.0)
        crudo, _ = tr.generar_sintetico(tr.MODOS[MODE], fs=FS, segundos=2.0,
                                        snr_db=6)
        datos = crudo.tobytes()
        paso = int(FS * 0.4) * 2
        imagenes = []
        pos = 0
        for _ in range(8):  # flujo continuo, la ventana se desliza
            trozo = datos[pos:pos + paso]
            pos = (pos + paso) % len(datos)
            motor.push(trozo)
            resultado = motor.procesar()
            if resultado is not None:
                imagenes.append(resultado)
        self.assertGreaterEqual(len(imagenes), 4)
        img, stats = imagenes[-1]
        self.assertEqual(img.shape[0], 1080)
        self.assertGreater(stats["cuadros"], 0)
        self.assertGreater(float(img.std()), 5)  # hay estructura, no plano

    def test_sin_ventana_no_produce(self):
        motor = live.MotorLive(MODE, FS, window_seconds=2.0)
        motor.push(b"\x80" * 1000)
        self.assertIsNone(motor.procesar())


@unittest.skipUnless(os.name == "posix", "scripts falsos POSIX")
class TestSesionLive(unittest.TestCase):
    def test_sesion_con_rtl_sdr_falso_en_flujo(self):
        with tempfile.TemporaryDirectory() as tmp:
            crudo, _ = tr.generar_sintetico(tr.MODOS[MODE], fs=FS,
                                            segundos=1.0, snr_db=6)
            iq = os.path.join(tmp, "flujo.iq")
            crudo.tofile(iq)
            # rtl_sdr falso: -h arranca; en flujo repite el IQ sintético.
            with open(os.path.join(tmp, "rtl_sdr"), "w") as fh:
                fh.write("#!/bin/sh\n"
                         "if [ \"$1\" = \"-h\" ]; then exit 0; fi\n"
                         f"while true; do cat {iq}; done\n")
            with open(os.path.join(tmp, "rtl_test"), "w") as fh:
                fh.write("#!/bin/sh\n"
                         "echo 'Found 1 device(s):'\n"
                         "echo '  0:  Generic RTL2832U OEM'\n"
                         "echo 'Found Rafael Micro R820T tuner'\n"
                         "sleep 30\n")
            for nombre in ("rtl_sdr", "rtl_test"):
                os.chmod(os.path.join(tmp, nombre), 0o755)
            frames, errores = [], []
            cfg = live.ConfigLive(
                mode=MODE, rtl_sdr_path=os.path.join(tmp, "rtl_sdr"),
                fs=FS, auto_harmonic=False, frames=30, window_seconds=1.0,
                interval_s=0.2)
            sesion = live.SesionLive(
                cfg, on_frame=lambda img, st: frames.append(st),
                on_error=errores.append)
            sesion.start()
            limite = time.time() + 30
            while len(frames) < 3 and time.time() < limite and not errores:
                time.sleep(0.1)
            sesion.stop()
            self.assertEqual(errores, [])
            self.assertGreaterEqual(len(frames), 3)
            self.assertEqual(frames[-1]["freq_mhz"], cfg.freq_mhz)


if __name__ == "__main__":
    unittest.main()


def _cand(n, freq, puntaje=None, error=""):
    import tempest_auto as auto
    c = auto.Candidato(n, freq)
    c.puntaje_db = puntaje
    c.error = error
    return c


class TestSeleccionCanal(unittest.TestCase):
    def setUp(self):
        self.cands = [_cand(2, 297.0, 11.0), _cand(3, 445.5, 21.0),
                      _cand(4, 594.0, 15.0), _cand(5, 742.5, None, "ocupado")]

    def test_sin_seleccion_elige_mejor(self):
        self.assertEqual(live.elegir_candidato(self.cands).armonico, 3)

    def test_seleccion_manda_aunque_no_sea_mejor(self):
        elegido = live.elegir_candidato(self.cands, armonico_seleccionado=4)
        self.assertEqual((elegido.armonico, elegido.freq_mhz), (4, 594.0))

    def test_seleccion_debil_se_respeta(self):
        # x2 puntúa 11 dB (< umbral 13): sin selección abortaría por débil
        # si fuera el mejor; seleccionándolo a mano se ve igual.
        elegido = live.elegir_candidato(self.cands, armonico_seleccionado=2)
        self.assertEqual(elegido.armonico, 2)

    def test_todos_debiles_sin_seleccion_aborta(self):
        debiles = [_cand(2, 297.0, 10.0), _cand(3, 445.5, 11.0)]
        with self.assertRaises(Exception):
            live.elegir_candidato(debiles)
        self.assertEqual(
            live.elegir_candidato(debiles, force_weak=True).armonico, 3)
        self.assertEqual(
            live.elegir_candidato(debiles, armonico_seleccionado=2).armonico, 2)

    def test_seleccion_con_error_o_ausente(self):
        with self.assertRaises(Exception):
            live.elegir_candidato(self.cands, armonico_seleccionado=5)
        with self.assertRaises(Exception):
            live.elegir_candidato(self.cands, armonico_seleccionado=9)

    def test_ordenar_mejor_primero_errores_al_final(self):
        orden = [c.armonico for c in live.ordenar_candidatos(self.cands)]
        self.assertEqual(orden, [3, 4, 2, 5])

    def test_escanear_canales_con_inyeccion(self):
        cfg = live.ConfigLive(mode=MODE, fs=FS, max_harmonics=4)
        puntajes = {}

        def capturar(binario, freq, muestras, ruta):
            with open(ruta, "wb") as fh:
                fh.write(b"\x80" * 8192)
            puntajes[freq] = 20.0 if freq > 400 else 10.0

        binario, dongle, cands = live.escanear_canales(
            cfg,
            detectar=lambda: {"disponible": True, "binario": "/bin/rtl_sdr",
                              "dispositivos": ["Generic RTL2832U OEM"]},
            capturar=capturar,
            puntuar=lambda ruta, cand: (puntajes[cand.freq_mhz], 0.0))
        self.assertEqual(binario, "/bin/rtl_sdr")
        self.assertEqual(len(cands), 4)
        self.assertTrue(all(c.puntaje_db is not None for c in cands))
        mejor = live.mejor_candidato(cands)
        self.assertGreater(mejor.freq_mhz, 400)

    def test_motor_reiniciar_vacia_ventana(self):
        motor = live.MotorLive(MODE, FS, frames=30, window_seconds=1.0)
        motor.push(b"\x80" * int(FS * 2))
        self.assertTrue(motor.listo())
        motor.reiniciar()
        self.assertFalse(motor.listo())
        self.assertIsNone(motor.procesar())


@unittest.skipUnless(os.name == "posix", "scripts falsos POSIX")
class TestCambioCanalEnVivo(unittest.TestCase):
    def test_cambiar_canal_sin_detener_sesion(self):
        with tempfile.TemporaryDirectory() as tmp:
            crudo, _ = tr.generar_sintetico(tr.MODOS[MODE], fs=FS,
                                            segundos=1.0, snr_db=6)
            iq = os.path.join(tmp, "flujo.iq")
            crudo.tofile(iq)
            registro = os.path.join(tmp, "frecuencias.log")
            with open(os.path.join(tmp, "rtl_sdr"), "w") as fh:
                fh.write("#!/bin/sh\n"
                         "if [ \"$1\" = \"-h\" ]; then exit 0; fi\n"
                         f"echo \"$@\" >> {registro}\n"
                         f"while true; do cat {iq}; done\n")
            with open(os.path.join(tmp, "rtl_test"), "w") as fh:
                fh.write("#!/bin/sh\n"
                         "echo 'Found 1 device(s):'\n"
                         "echo '  0:  Generic RTL2832U OEM'\n"
                         "echo 'Found Rafael Micro R820T tuner'\n"
                         "sleep 30\n")
            for nombre in ("rtl_sdr", "rtl_test"):
                os.chmod(os.path.join(tmp, nombre), 0o755)
            frames, errores, estados = [], [], []
            cfg = live.ConfigLive(
                mode=MODE, rtl_sdr_path=os.path.join(tmp, "rtl_sdr"),
                fs=FS, freq_mhz=445.5, auto_harmonic=False, frames=30,
                window_seconds=1.0, interval_s=0.2)
            sesion = live.SesionLive(
                cfg, on_frame=lambda img, st: frames.append(dict(st)),
                on_status=estados.append, on_error=errores.append)
            # Antes de arrancar no hay proceso que resintonizar.
            self.assertFalse(sesion.cambiar_canal(594.0, 4))
            sesion.start()
            limite = time.time() + 30
            while len(frames) < 2 and time.time() < limite and not errores:
                time.sleep(0.1)
            self.assertGreaterEqual(len(frames), 2)
            self.assertEqual(frames[-1]["freq_mhz"], 445.5)

            # Selección de otro canal con el video corriendo.
            self.assertTrue(sesion.cambiar_canal(594.0, 4))
            antes = len(frames)
            limite = time.time() + 30
            while (not any(f["freq_mhz"] == 594.0 for f in frames[antes:])
                   and time.time() < limite and not errores):
                time.sleep(0.1)
            sesion.stop()
            self.assertEqual(errores, [])
            nuevos = [f for f in frames[antes:] if f["freq_mhz"] == 594.0]
            self.assertGreaterEqual(len(nuevos), 1)
            self.assertEqual(nuevos[-1]["armonico"], 4)
            with open(registro) as fh:
                lanzamientos = fh.read()
            self.assertIn("-f 445500000", lanzamientos)
            self.assertIn("-f 594000000", lanzamientos)
            self.assertTrue(any("Cambiando a canal x4" in e
                                for e in estados))
