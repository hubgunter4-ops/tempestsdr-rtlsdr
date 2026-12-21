#!/usr/bin/env python3
"""Diseño de antena Yagi y estimador de alcance para recepción de emanaciones.

Dada una frecuencia (p. ej. un armónico del reloj de píxel) y un número de
elementos, calcula longitudes y posiciones de corte, ganancia estimada,
longitud del mástil y ancho de haz aproximado. También estima el alcance
relativo frente a la antena telescópica según ganancia, LNA, promediado de
cuadros y paredes intermedias.

Uso por CLI:
  python3 yagi.py 445.5 15
"""
import math
import sys

C = 299_792_458.0


def disenar_yagi(freq_mhz, elementos):
    """Devuelve (lista de elementos, ganancia_dbi, mastil_cm, ancho_haz_grados).

    Cada elemento: (nombre, longitud_cm, posicion_desde_reflector_cm).
    Diseño clásico tipo DL6WU simplificado, varilla de 6-8 mm.
    """
    if elementos < 3:
        raise ValueError("una Yagi necesita al menos 3 elementos")
    lam = C / (freq_mhz * 1e6)  # metros
    elems = []
    # Reflector
    elems.append(("Reflector", 0.495 * lam, 0.0))
    # Dipolo alimentado
    pos = 0.20 * lam
    elems.append(("Dipolo", 0.473 * lam, pos))
    # Directores con longitudes decrecientes y espaciados crecientes
    n_dir = elementos - 2
    for i in range(n_dir):
        if i == 0:
            pos += 0.20 * lam
        else:
            pos += min(0.22 + 0.005 * i, 0.25) * lam
        longitud = max(0.442 - 0.003 * i, 0.400) * lam
        elems.append((f"Director {i + 1}", longitud, pos))
    mastil = pos
    boom_lam = mastil / lam
    ganancia = 9.8 + 10 * math.log10(max(boom_lam, 0.1) / 0.7)
    ancho_haz = 55 * math.sqrt(0.85 / max(boom_lam, 0.1))
    tabla = [(nombre, longitud * 100, posicion * 100)
             for nombre, longitud, posicion in elems]
    return tabla, ganancia, mastil * 100, ancho_haz


def estimar_alcance(distancia_base_m, ganancia_yagi_dbi, lna=False,
                    cuadros=600, cuadros_base=120, paredes=0, perdida_pared_db=8.0):
    """Alcance estimado en metros frente a la línea base con antena telescópica.

    distancia_base_m: distancia a la que ya lees con la telescópica (~2 dBi).
    Suma ganancia de antena, mejora de figura de ruido del LNA (~6 dB),
    ganancia de proceso por promediado y resta pérdida por paredes.
    """
    db = (ganancia_yagi_dbi - 2.0)
    if lna:
        db += 6.0
    if cuadros > 0 and cuadros_base > 0:
        db += 10 * math.log10(cuadros / cuadros_base)
    db -= paredes * perdida_pared_db
    return distancia_base_m * 10 ** (db / 20), db


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 1
    freq, elementos = float(argv[1]), int(argv[2])
    tabla, ganancia, mastil, haz = disenar_yagi(freq, elementos)
    print(f"Yagi {elementos} elementos para {freq} MHz — ganancia estimada "
          f"{ganancia:.1f} dBi, mástil {mastil:.0f} cm, haz ~{haz:.0f}°")
    print(f"{'Elemento':<14}{'Longitud (cm)':>14}{'Posición (cm)':>15}")
    for nombre, longitud, posicion in tabla:
        print(f"{nombre:<14}{longitud:>14.1f}{posicion:>15.1f}")
    alcance, db = estimar_alcance(2.0, ganancia, lna=True, cuadros=600)
    print(f"\nAlcance estimado (base 2 m con telescópica, LNA, 600 cuadros, "
          f"sin paredes): {alcance:.0f} m (+{db:.0f} dB, espacio libre)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
