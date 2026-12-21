#!/usr/bin/env python3
"""Pruebas de la automatización sin hardware: dongle y captura inyectados.

  python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempest_auto as auto
import tempest_recon as tr

MODE = "1920x1080@60"
FS = 2_400_000


def dongle_ok():
    return {"disponible": True, "binario": "/bin/true", "metodo": "rtl_test",
            "dispositivos": ["Generic RTL2832U OEM"], 
            "sintonizador": "Found Rafael Micro R820T tuner", "error": ""}


class CapturaFalsa:
    """Escribe emanación sintética en el armónico bueno y ruido en el resto."""

    def __init__(self, freq_buena_mhz):
        self.freq_buena = freq_buena_mhz
        self.llamadas = []

    def __call__(self, freq_mhz, muestras, ruta):
        self.llamadas.append((freq_mhz, muestras, ruta))
        segundos = muestras / FS
        if abs(freq_mhz - self.freq_buena) < 0.01:
            crudo, _ = tr.generar_sintetico(tr.MODOS[MODE], fs=FS,
                                            segundos=segundos, snr_db=6)
        else:
            rng = np.random.default_rng(int(freq_mhz))
            crudo = rng.integers(0, 256, muestras * 2, dtype=np.uint8)
        crudo.tofile(ruta)
        return os.path.getsize(ruta)


class TestCandidatos(unittest.TestCase):
    def test_evita_bandas_ruidosas_y_fundamental(self):
        cands = auto.candidatos_armonicos(MODE, 6)
        # x4=594 TV UHF y x6=891 celular 850 quedan fuera por ruidosos.
        self.assertEqual([c.armonico for c in cands], [2, 3, 5, 7, 8, 9])
        self.assertTrue(all(not c.nota for c in cands))

    def test_modo_invalido(self):
        with self.assertRaises(auto.AutoError):
            auto.candidatos_armonicos("9999x9999@99")


class TestPuntaje(unittest.TestCase):
    def test_sintetica_supera_ruido(self):
        with tempfile.TemporaryDirectory() as tmp:
            buena = os.path.join(tmp, "buena.iq")
            crudo, _ = tr.generar_sintetico(tr.MODOS[MODE], fs=FS,
                                            segundos=0.5, snr_db=0)
            crudo.tofile(buena)
            ruido = os.path.join(tmp, "ruido.iq")
            np.random.default_rng(3).integers(
                0, 256, FS, dtype=np.uint8).tofile(ruido)
            p_buena, _, _ = auto.puntuar_iq(buena, FS, MODE)
            p_ruido, _, _ = auto.puntuar_iq(ruido, FS, MODE)
            self.assertGreater(p_buena, auto.UMBRAL_SENAL_DB)
            self.assertLess(p_ruido, auto.UMBRAL_SENAL_DB)
            self.assertGreater(p_buena - p_ruido, 5)


class TestFlujoCompleto(unittest.TestCase):
    def cfg(self, tmp, **kw):
        base = dict(mode=MODE, fs=FS, duration_s=2, probe_seconds=0.5,
                    max_harmonics=4, output_dir=tmp)
        base.update(kw)
        return auto.ConfigAuto(**base)

    def test_elige_mejor_captura_y_reconstruye(self):
        with tempfile.TemporaryDirectory() as tmp:
            # x3 = 445.5 MHz lleva la emanación; el resto, ruido.
            falsa = CapturaFalsa(445.5)
            progreso = []
            r = auto.ejecutar_auto(
                self.cfg(tmp), log=lambda m: None,
                progreso=lambda p, m: progreso.append(p),
                capturar=falsa, detectar=dongle_ok)
            self.assertEqual(r.elegido.armonico, 3)
            self.assertTrue(os.path.isfile(r.iq_path))
            self.assertTrue(os.path.isfile(r.png_path))
            self.assertGreater(r.cuadros, 0)
            self.assertEqual(progreso[-1], 100)
            with open(r.metadata_path, encoding="utf-8") as fh:
                meta = json.load(fh)
            self.assertEqual(meta["estado"], "ok")
            self.assertEqual(meta["elegido"]["armonico"], 3)
            self.assertTrue(meta["dongle"]["disponible"])
            # Sondas borradas por defecto.
            self.assertFalse(os.path.exists(
                os.path.join(r.sesion_dir, "sondas")))

    def test_sin_dongle_no_captura(self):
        with tempfile.TemporaryDirectory() as tmp:
            falsa = CapturaFalsa(445.5)
            sin = dict(dongle_ok(), disponible=False,
                       error="No se encontró «rtl_sdr».")
            with self.assertRaises(auto.AutoError):
                auto.ejecutar_auto(self.cfg(tmp), capturar=falsa,
                                   detectar=lambda: sin)
            self.assertEqual(falsa.llamadas, [])

    def test_senal_debil_aborta_antes_de_captura_larga(self):
        with tempfile.TemporaryDirectory() as tmp:
            falsa = CapturaFalsa(-1)  # ningún armónico lleva señal
            with self.assertRaises(auto.AutoError):
                auto.ejecutar_auto(self.cfg(tmp), capturar=falsa,
                                   detectar=dongle_ok)
            # Solo sondas (0.5 s), ninguna captura larga de 2 s.
            self.assertTrue(all(m == int(0.5 * FS)
                                for _, m, _ in falsa.llamadas))

    def test_force_weak_captura_igual(self):
        with tempfile.TemporaryDirectory() as tmp:
            falsa = CapturaFalsa(-1)
            r = auto.ejecutar_auto(
                self.cfg(tmp, force_weak=True, reconstruct=False),
                capturar=falsa, detectar=dongle_ok)
            self.assertTrue(os.path.isfile(r.iq_path))
            self.assertEqual(r.png_path, "")

    def test_cancelacion(self):
        with tempfile.TemporaryDirectory() as tmp:
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(auto.AutoCancelado):
                auto.ejecutar_auto(self.cfg(tmp), cancel=cancel,
                                   capturar=CapturaFalsa(445.5),
                                   detectar=dongle_ok)

    def test_no_sobrescribe_sesiones(self):
        with tempfile.TemporaryDirectory() as tmp:
            r1 = auto.ejecutar_auto(self.cfg(tmp, reconstruct=False),
                                    capturar=CapturaFalsa(445.5),
                                    detectar=dongle_ok)
            r2 = auto.ejecutar_auto(self.cfg(tmp, reconstruct=False),
                                    capturar=CapturaFalsa(445.5),
                                    detectar=dongle_ok)
            self.assertNotEqual(r1.sesion_dir, r2.sesion_dir)
            self.assertTrue(os.path.isfile(r1.iq_path))
            self.assertTrue(os.path.isfile(r2.iq_path))


class TestDeteccion(unittest.TestCase):
    def test_binario_ausente(self):
        info = auto.detectar_dongle("rtl_sdr_que_no_existe_xyz")
        self.assertFalse(info["disponible"])
        self.assertIn("No se encontró", info["error"])

    def test_parseo_rtl_test(self):
        salida = ("Found 1 device(s):\n  0:  Generic RTL2832U OEM\n"
                  "Found Rafael Micro R820T tuner\n")
        info = auto._parsear_salida_rtl(salida)
        self.assertEqual(info["dispositivos"], ["Generic RTL2832U OEM"])
        self.assertIn("R820T", info["sintonizador"])

    def test_parseo_sin_dispositivo(self):
        info = auto._parsear_salida_rtl("No supported devices found.\n")
        self.assertTrue(info["error"])

    @unittest.skipUnless(os.name == "posix", "scripts falsos POSIX")
    def test_deteccion_con_rtl_test_falso(self):
        with tempfile.TemporaryDirectory() as tmp:
            for nombre, cuerpo in (
                    ("rtl_sdr", "#!/bin/sh\nexit 0\n"),
                    ("rtl_test",
                     "#!/bin/sh\n"
                     "echo 'Found 1 device(s):'\n"
                     "echo '  0:  Generic RTL2832U OEM'\n"
                     "echo 'Found Rafael Micro R820T tuner'\n"
                     "sleep 30\n")):
                ruta = os.path.join(tmp, nombre)
                with open(ruta, "w") as fh:
                    fh.write(cuerpo)
                os.chmod(ruta, 0o755)
            info = auto.detectar_dongle(os.path.join(tmp, "rtl_sdr"),
                                        timeout=1.0)
            self.assertTrue(info["disponible"], info)
            self.assertEqual(info["metodo"], "rtl_test")
            self.assertIn("R820T", info["sintonizador"])

    @unittest.skipUnless(os.name == "posix", "scripts falsos POSIX")
    def test_fallback_si_binario_roto_undefined_symbol(self):
        # Caso real: /usr/local/bin/rtl_sdr muere con undefined symbol
        # rtlsdr_set_dithering; debe caer al rtl_sdr bueno de /usr/bin.
        with tempfile.TemporaryDirectory() as tmp:
            roto = os.path.join(tmp, "local", "rtl_sdr")
            bueno_dir = os.path.join(tmp, "usrbin")
            os.makedirs(os.path.dirname(roto))
            os.makedirs(bueno_dir)
            with open(roto, "w") as fh:
                fh.write("#!/bin/sh\n"
                         "echo 'rtl_sdr: symbol lookup error: rtl_sdr: "
                         "undefined symbol: rtlsdr_set_dithering' >&2\n"
                         "exit 127\n")
            os.chmod(roto, 0o755)
            for nombre, cuerpo in (
                    ("rtl_sdr", "#!/bin/sh\nexit 0\n"),
                    ("rtl_test",
                     "#!/bin/sh\n"
                     "echo 'Found 1 device(s):'\n"
                     "echo '  0:  Generic RTL2832U OEM'\n"
                     "echo 'Found Rafael Micro R820T tuner'\n"
                     "sleep 30\n")):
                ruta = os.path.join(bueno_dir, nombre)
                with open(ruta, "w") as fh:
                    fh.write(cuerpo)
                os.chmod(ruta, 0o755)
            bueno = os.path.join(bueno_dir, "rtl_sdr")
            info = auto.detectar_dongle(roto, timeout=1.0,
                                        rutas_fallback=[bueno])
            self.assertTrue(info["disponible"], info)
            self.assertEqual(info["binario"], bueno)
            self.assertEqual(info["fallback_desde"], roto)
            self.assertIn("undefined symbol", info["intentos"][0]["error"])


if __name__ == "__main__":
    unittest.main()
