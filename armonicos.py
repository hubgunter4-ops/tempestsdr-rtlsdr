#!/usr/bin/env python3
"""Calculadora de armónicos de reloj de píxel para TempestSDR con RTL-SDR (RTL2832U).

Dado el modo de video (resolución y refresco) o el reloj de píxel directo,
lista las frecuencias armónicas donde suele aparecer la emanación del monitor
dentro del rango del RTL-SDR (~24 a 1766 MHz con sintonizador R820T2).

Uso:
  python3 armonicos.py 1920 1080 60
  python3 armonicos.py --pixelclock 148.5
  python3 armonicos.py            # tabla de modos comunes
"""
import sys

# Relojes de píxel conocidos (MHz) para modos comunes, blanking estándar/CEA.
MODOS = {
    (1024, 768, 60): 65.0,
    (1280, 1024, 60): 108.0,
    (1366, 768, 60): 85.5,
    (1600, 900, 60): 108.0,
    (1920, 1080, 60): 148.5,
    (1920, 1080, 144): 346.5,
    (2560, 1440, 60): 241.5,
    (2560, 1440, 144): 586.0,
    (3840, 2160, 30): 297.0,
    (3840, 2160, 60): 594.0,
}

RTL_MIN, RTL_MAX = 24.0, 1766.0

# Bandas con emisores fuertes que conviene evitar al sintonizar.
BANDAS_RUIDOSAS = [
    (88.0, 108.0, "FM comercial"),
    (470.0, 608.0, "TV UHF (varía por región)"),
    (824.0, 894.0, "celular 850"),
    (1850.0, 1990.0, "celular 1900 (fuera de rango)"),
]


def pixel_clock_cvt_rb(w, h, hz):
    """Aproximación CVT reduced-blanking del reloj de píxel en MHz."""
    h_total = w + 160
    v_total = h + 30  # aproximación de blanking vertical RB
    return h_total * v_total * hz / 1e6


def armonicos(pixel_clock_mhz):
    filas = []
    n = 1
    while pixel_clock_mhz * n <= RTL_MAX:
        f = pixel_clock_mhz * n
        if f >= RTL_MIN:
            nota = ""
            for lo, hi, nombre in BANDAS_RUIDOSAS:
                if lo <= f <= hi:
                    nota = f"ojo: {nombre}"
                    break
            filas.append((n, f, nota))
        n += 1
    return filas


def mostrar(etiqueta, pixel_clock_mhz):
    print(f"\n{etiqueta} — reloj de píxel {pixel_clock_mhz:.2f} MHz")
    for n, f, nota in armonicos(pixel_clock_mhz):
        print(f"  x{n:<2} {f:9.2f} MHz  {nota}")


def main(argv):
    if len(argv) == 3 and argv[1] == "--pixelclock":
        mostrar("Modo manual", float(argv[2]))
    elif len(argv) == 4:
        w, h, hz = int(argv[1]), int(argv[2]), float(argv[3])
        pc = MODOS.get((w, h, int(hz)))
        if pc is None:
            pc = pixel_clock_cvt_rb(w, h, hz)
            mostrar(f"{w}x{h}@{hz:g} Hz (estimado CVT-RB, verifica el real)", pc)
        else:
            mostrar(f"{w}x{h}@{hz:g} Hz", pc)
        print("\nEn TempestSDR captura: ancho, alto y refresco exactos del monitor.")
        print("Sintoniza cada armónico y busca la portadora que desaparece al apagar la pantalla.")
    else:
        for (w, h, hz), pc in sorted(MODOS.items()):
            mostrar(f"{w}x{h}@{hz} Hz", pc)


if __name__ == "__main__":
    main(sys.argv)
