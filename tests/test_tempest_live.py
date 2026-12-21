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
