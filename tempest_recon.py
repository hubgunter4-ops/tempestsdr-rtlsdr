#!/usr/bin/env python3
"""Reconstrucción de video desde emanaciones RF (estilo TempestSDR) para RTL-SDR.

Toma una captura IQ cruda de un RTL2832U (formato de `rtl_sdr`: uint8 I/Q
intercalado) sintonizada en un armónico del reloj de píxel del monitor, demodula
en amplitud y reconstruye la imagen usando la estructura de sincronía del modo
de video. Promedia varios cuadros para bajar el ruido.

Captura de ejemplo (1920x1080@60, armónico x3 = 445.5 MHz):
  rtl_sdr -f 445500000 -s 2400000 -g 40 captura.iq
  python3 tempest_recon.py captura.iq --mode 1920x1080@60 --out pantalla.png

Prueba sin hardware (genera una emanación sintética y la reconstruye):
  python3 tempest_recon.py --synthetic --mode 1920x1080@60 --out prueba.png

Solo para medir emanaciones de tu propio equipo.
"""
import argparse
import sys

import numpy as np

# modo -> (ancho, alto, refresco, reloj de píxel MHz, htotal, vtotal)
MODOS = {
    "1024x768@60": (1024, 768, 60.0, 65.0, 1344, 806),
    "1280x1024@60": (1280, 1024, 60.0, 108.0, 1688, 1066),
    "1366x768@60": (1366, 768, 60.0, 85.5, 1792, 795),
    "1920x1080@60": (1920, 1080, 60.0, 148.5, 2200, 1125),
    "2560x1440@60": (2560, 1440, 60.0, 241.5, 2720, 1481),
    "3840x2160@60": (3840, 2160, 60.0, 594.0, 4400, 2250),
}


def cargar_iq(ruta):
    datos = np.fromfile(ruta, dtype=np.uint8).astype(np.float32)
    if datos.size % 2:
        datos = datos[:-1]
    iq = (datos[0::2] - 127.5) / 127.5 + 1j * (datos[1::2] - 127.5) / 127.5
    return iq.astype(np.complex64)


def demodular_am(iq):
    """La emanación de video modula en amplitud la portadora: |IQ| es el video."""
    amp = np.abs(iq).astype(np.float64)
    # Quita deriva lenta (DC) con media móvil larga. Por suma acumulada:
    # np.convolve directo con ventana 4096 es O(n·ventana) y hacía el
    # en vivo inviable (~10 s por imagen); esto es O(n).
    ventana = min(4096, len(amp))
    mitad = ventana // 2
    extendida = np.pad(amp, mitad, mode="edge")
    acumulado = np.concatenate([[0.0], np.cumsum(extendida)])
    deriva = (acumulado[ventana:ventana + len(amp)]
              - acumulado[:len(amp)]) / ventana
    return amp - deriva


def refinar_periodo_linea(senal, fs, spl_esperado):
    """Estima el periodo real de línea buscando la raya espectral de la tasa
    de línea y sus armónicos en la señal demodulada.

    El reloj del monitor y el del RTL-SDR difieren en ppm; sin este ajuste la
    imagen se inclina y el promedio de cuadros la borra. La FFT de una captura
    de segundos da resolución de sub-Hz, suficiente para alinear cuadros.
    """
    n = min(len(senal), int(fs * 4))
    x = (senal[:n] - np.mean(senal[:n])) * np.hanning(n)
    nfft = 1 << int(np.ceil(np.log2(n * 4)))
    espectro = np.abs(np.fft.rfft(x, n=nfft))
    freqs = np.fft.rfftfreq(nfft, d=1.0 / fs)
    tasa_esperada = fs / spl_esperado
    estimaciones, pesos = [], []
    for k in (1, 2, 3, 4):
        objetivo = tasa_esperada * k
        if objetivo > fs / 2 * 0.95:
            break
        mascara = (freqs > objetivo * 0.995) & (freqs < objetivo * 1.005)
        idx = np.where(mascara)[0]
        if idx.size == 0:
            continue
        pico = idx[np.argmax(espectro[idx])]
        # Interpolación parabólica del pico.
        if 0 < pico < len(espectro) - 1:
            a, b, c = espectro[pico - 1], espectro[pico], espectro[pico + 1]
            delta = 0.5 * (a - c) / (a - 2 * b + c + 1e-12)
        else:
            delta = 0.0
        f_pico = (pico + delta) * fs / nfft
        estimaciones.append(f_pico / k)
        pesos.append(espectro[pico])
    if not estimaciones:
        return spl_esperado
    tasa = np.average(estimaciones, weights=pesos)
    return fs / tasa


def reconstruir(senal, fs, modo, cuadros_max=120, ancho_salida=None, spl_fijo=None):
    ancho, alto, refresco, pc_mhz, htotal, vtotal = modo
    tasa_linea = refresco * vtotal
    spl_esperado = fs / tasa_linea
    spl = spl_fijo if spl_fijo else refinar_periodo_linea(senal, fs, spl_esperado)
    spf = spl * vtotal  # muestras por cuadro

    cuadros = int(len(senal) // spf)
    if cuadros < 1:
        raise ValueError("captura demasiado corta: ni un cuadro completo")
    cuadros = min(cuadros, cuadros_max)

    if ancho_salida is None:
        ancho_salida = max(16, int(round(spl)))
    # Rejilla de muestreo: cuadros x líneas x columnas, interpolada.
    cols = (np.arange(ancho_salida) + 0.5) * (spl / ancho_salida)
    lineas = np.arange(vtotal) * spl
    base = (lineas[:, None] + cols[None, :]).ravel()
    x = np.arange(len(senal), dtype=np.float64)
    marcos = np.empty((cuadros, vtotal, ancho_salida), dtype=np.float64)
    for f in range(cuadros):
        marcos[f] = np.interp(base + f * spf, x, senal).reshape(vtotal, ancho_salida)

    # Alineación por cuadro: el error residual de reloj desplaza cada cuadro
    # unas muestras respecto al anterior; sin corregir, el promedio borra el
    # detalle horizontal. Se alinea cada cuadro contra una plantilla por
    # correlación circular de su perfil de columnas.
    def alinear(marcos, plantilla):
        perfil_t = plantilla.mean(axis=0)
        perfil_t = perfil_t - perfil_t.mean()
        fft_t = np.fft.rfft(perfil_t)
        salida = np.zeros_like(marcos[0])
        for marco in marcos:
            perfil = marco.mean(axis=0)
            perfil = perfil - perfil.mean()
            corr = np.fft.irfft(np.fft.rfft(perfil) * np.conj(fft_t),
                                 n=ancho_salida)
            desplazamiento = int(np.argmax(corr))
            if desplazamiento > ancho_salida // 2:
                desplazamiento -= ancho_salida
            # argmax da el desplazamiento del marco respecto a la plantilla;
            # corregir es rodar en sentido contrario.
            salida += np.roll(marco, -desplazamiento, axis=1)
        return salida / len(marcos)

    plantilla = marcos[: min(10, cuadros)].mean(axis=0)
    img = alinear(marcos, plantilla)
    img = alinear(marcos, img)  # segunda pasada con plantilla refinada

    # Alineación vertical: la banda de blanking es la más oscura; va al final.
    medias = img.mean(axis=1)
    alto_blank = vtotal - alto
    # Busca el desplazamiento que concentra el blanking en las últimas filas.
    mejor, mejor_val = 0, None
    acumulado_medias = np.concatenate([[0], np.cumsum(np.concatenate([medias, medias]))])
    for desp in range(vtotal):
        ini = desp + alto
        val = acumulado_medias[ini + alto_blank] - acumulado_medias[ini]
        if mejor_val is None or val < mejor_val:
            mejor, mejor_val = desp, val
    img = np.roll(img, -mejor, axis=0)[:alto]

    # Alineación horizontal equivalente con el blanking de línea.
    medias_col = img.mean(axis=0)
    ancho_activo = max(8, int(round(ancho_salida * ancho / htotal)))
    ancho_blank = ancho_salida - ancho_activo
    if ancho_blank > 0:
        acum_col = np.concatenate([[0], np.cumsum(np.concatenate([medias_col, medias_col]))])
        mejor_c, mejor_vc = 0, None
        for desp in range(ancho_salida):
            ini = desp + ancho_activo
            val = acum_col[ini + ancho_blank] - acum_col[ini]
            if mejor_vc is None or val < mejor_vc:
                mejor_c, mejor_vc = desp, val
        img = np.roll(img, -mejor_c, axis=1)[:, :ancho_activo]
    return img, spl, cuadros


def guardar_png(img, ruta, invertir=False):
    from PIL import Image

    lo, hi = np.percentile(img, [1, 99])
    norm = np.clip((img - lo) / (hi - lo + 1e-12), 0, 1)
    if invertir:
        norm = 1 - norm
    arr = (norm * 255).astype(np.uint8)
    im = Image.fromarray(arr, mode="L")
    # Escala horizontal para que se pueda mirar (la resolución real es baja).
    escala = max(1, 960 // max(1, arr.shape[1]))
    if escala > 1:
        im = im.resize((arr.shape[1] * escala, arr.shape[0]), Image.NEAREST)
    im.save(ruta)


def generar_sintetico(modo, fs=2_400_000, segundos=2.0, snr_db=18.0, semilla=7):
    """Simula la emanación de un monitor mostrando un patrón de prueba."""
    from PIL import Image, ImageDraw

    ancho, alto, refresco, pc_mhz, htotal, vtotal = modo
    im = Image.new("L", (ancho, alto), 0)
    d = ImageDraw.Draw(im)
    d.rectangle([ancho * 0.08, alto * 0.08, ancho * 0.92, alto * 0.30], fill=255)
    d.rectangle([ancho * 0.08, alto * 0.40, ancho * 0.55, alto * 0.58], fill=200)
    d.rectangle([ancho * 0.08, alto * 0.68, ancho * 0.80, alto * 0.86], fill=255)
    for i in range(8):  # barras verticales
        x0 = ancho * (0.62 + i * 0.04)
        d.rectangle([x0, alto * 0.40, x0 + ancho * 0.02, alto * 0.58], fill=255)
    pix = np.asarray(im, dtype=np.float64) / 255.0

    n = int(fs * segundos)
    t = np.arange(n) / fs
    # Posición del haz en cada instante (con leve error de reloj, como el real).
    pc = pc_mhz * 1e6 * 1.00003
    pos = t * pc
    col = (pos % htotal).astype(int)
    linea = ((pos // htotal) % vtotal).astype(int)
    activa = (col < ancho) & (linea < alto)
    amp = np.full(n, 0.15)
    amp[activa] = 0.15 + 0.85 * pix[linea[activa], col[activa]]
    # Ancho de banda limitado del receptor: suavizado corto.
    amp = np.convolve(amp, np.ones(3) / 3, mode="same")
    portadora = np.exp(2j * np.pi * 300_000 * t)
    rng = np.random.default_rng(semilla)
    ruido = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / np.sqrt(2)
    potencia_senal = np.mean(amp**2)
    sigma = np.sqrt(potencia_senal / (10 ** (snr_db / 10)))
    iq = amp * portadora + sigma * ruido
    iq /= np.max(np.abs(iq)) * 1.05
    crudo = np.empty(2 * n, dtype=np.uint8)
    crudo[0::2] = np.clip(iq.real * 127.5 + 127.5, 0, 255)
    crudo[1::2] = np.clip(iq.imag * 127.5 + 127.5, 0, 255)
    return crudo, pix


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("iq", nargs="?", help="archivo IQ crudo de rtl_sdr")
    ap.add_argument("--mode", default="1920x1080@60", choices=sorted(MODOS))
    ap.add_argument("--fs", type=float, default=2_400_000, help="tasa de muestreo Hz")
    ap.add_argument("--frames", type=int, default=120, help="cuadros a promediar")
    ap.add_argument("--invert", action="store_true", help="invierte el contraste")
    ap.add_argument("--synthetic", action="store_true", help="prueba sin hardware")
    ap.add_argument("--out", default="pantalla.png")
    args = ap.parse_args()
    modo = MODOS[args.mode]

    if args.synthetic:
        crudo, _ = generar_sintetico(modo, fs=args.fs)
        crudo.tofile("sintetico.iq")
        iq = cargar_iq("sintetico.iq")
        print("Emanación sintética generada en sintetico.iq")
    elif args.iq:
        iq = cargar_iq(args.iq)
    else:
        ap.error("falta el archivo IQ (o usa --synthetic)")

    senal = demodular_am(iq)
    img, spl, cuadros = reconstruir(senal, args.fs, modo, cuadros_max=args.frames)
    guardar_png(img, args.out, invertir=args.invert)
    print(f"Modo {args.mode}: {cuadros} cuadros promediados, "
          f"{spl:.2f} muestras/línea, resolución horizontal efectiva "
          f"~{img.shape[1]} px. Imagen en {args.out}")


if __name__ == "__main__":
    sys.exit(main())
