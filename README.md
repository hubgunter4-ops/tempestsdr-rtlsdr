# Reconstrucción de video por emanaciones (TEMPEST) con RTL-SDR

Herramientas abiertas para reconstruir la imagen de **tu propio monitor** desde
su emanación RF, usando un RTL-SDR con chip RTL2832U. Es el mismo principio de
TempestSDR (Martin Marinov), pero en Python y fuera de línea: capturas IQ con
`rtl_sdr` y reconstruyes después, sin Java de 32 bits ni plugins ExtIO.

Validado con emanación sintética (ruido + error de reloj incluidos):
`prueba.png` es la reconstrucción del patrón de prueba desde la señal simulada.

## Requisitos

- RTL-SDR (RTL2832U + R820T2) con antena.
- Herramientas `rtl_sdr` (paquete rtl-sdr en Linux; en Windows, drivers con
  Zadig + binarios de rtl-sdr).
- Python 3 con `numpy` y `Pillow`.

## Panel gráfico (Tkinter)

Todo el flujo en una ventana con módulos seleccionables y su panel de
administración:

```
python3 tempest_panel.py
```

- **📡 Captura** — modo de video, armónico, frecuencia, ganancia, duración y
  archivo IQ; inicia/detiene `rtl_sdr` con barra de progreso.
- **🎚 Armónicos** — calcula las frecuencias según resolución/refresco o
  reloj de píxel directo; doble clic en una fila la envía a Captura.
- **📐 Calculadora Yagi** — tabla de cortes y posiciones según frecuencia y
  número de elementos (3–21), ganancia/mástil/haz estimados, exportable a
  texto, con estimador de alcance (LNA, cuadros promediados, paredes).
- **🖼 Reconstrucción** — elige el IQ, modo, cuadros e inversión; reconstruye
  en segundo plano y muestra la imagen en el panel.
- **🧪 Prueba sintética** — valida el flujo completo sin hardware.
- **⚙ Administración** — ruta de `rtl_sdr`, carpeta de salida, valores por
  defecto (persistentes en `settings.json`) y diagnóstico de dependencias y
  dispositivo.

En Ubuntu, si falta Tkinter: `sudo apt install python3-tk`. En Windows viene
con el instalador oficial de Python.

## Procedimiento (línea de comandos)

1. **Identifica el modo de tu monitor** (resolución y refresco exactos).
   Los modos con reloj de píxel bajo reconstruyen mejor: a 1024x768@60 hay
   ~50 muestras por línea; a 1920x1080@60, ~36. Si tu monitor lo permite,
   prueba primero en un modo bajo.

2. **Calcula los armónicos** donde buscar la emanación:

   ```
   python3 armonicos.py 1920 1080 60
   ```

3. **Encuentra la portadora.** Con SDR++ o SDR# sintoniza cada armónico con la
   pantalla mostrando un patrón de alto contraste (texto enorme blanco sobre
   negro, o franjas). La emanación es la señal que **desaparece al apagar la
   pantalla**. Acerca la antena al cable HDMI y a la parte trasera del monitor;
   el cable suele radiar más que la pantalla.

4. **Captura IQ** en el armónico elegido (ejemplo x3 de 1080p60 = 445.5 MHz),
   ganancia manual alta sin saturar, 10–30 segundos:

   ```
   rtl_sdr -f 445500000 -s 2400000 -g 40 captura.iq
   ```

5. **Reconstruye:**

   ```
   python3 tempest_recon.py captura.iq --mode 1920x1080@60 --out pantalla.png
   ```

   Si la imagen sale en negativo, repite con `--invert`. Con `--frames`
   controlas cuántos cuadros se promedian (más cuadros = menos ruido, si la
   imagen en pantalla no cambia).

6. **Prueba sin hardware** (genera una emanación sintética y la reconstruye):

   ```
   python3 tempest_recon.py --synthetic --mode 1920x1080@60 --out prueba.png
   ```

## Límites honestos

- **Resolución horizontal baja:** con 2.4 MSps, a 1080p60 quedan ~31 píxeles
  efectivos de ancho. Se lee texto grande y se reconoce la estructura de la
  pantalla; el texto normal no. Un SDR de más ancho de banda (Airspy, HackRF)
  mejora esto en proporción directa.
- **Distancia corta:** metros, con línea de vista y antena cerca del cable.
  Es una demostración de laboratorio y una medición de tus propias
  emanaciones, no un equipo de interceptación a distancia.
- **La imagen debe estar quieta** durante la captura (el promedio de cuadros
  lo exige).
- El TempestSDR original reconstruye en vivo, pero con RTL-SDR exige Windows,
  plugin ExtIO, Java de 32 bits y runtime MinGW en el PATH. Este flujo fuera
  de línea evita todo eso a cambio de no ser en tiempo real.

## Archivos

- `tempest_panel.py` — panel Tkinter con los seis módulos (incl. Marauder ESP32) y administración.
- `tempest_recon.py` — demodulación AM, estimación de tasa de línea por FFT,
  alineación por cuadro y reconstrucción (también usable por CLI).
- `armonicos.py` — frecuencias armónicas del reloj de píxel dentro del rango
  del RTL-SDR, con aviso de bandas ruidosas.
- `yagi.py` — diseño de antena Yagi y estimador de alcance (también por CLI:
  `python3 yagi.py 445.5 15`).
- `prueba.png` — reconstrucción de la emanación sintética de validación.

Uso previsto: medir y entender las emanaciones de tu propio equipo.

## Módulo Marauder (NodeMCU-32S / ESP32)

El panel incluye un sexto módulo, **🛰 Marauder ESP32**: monitor serial de
la placa desde Ubuntu, sin dependencias nuevas (solo biblioteca estándar,
termios en modo raw). Detecta puertos `/dev/ttyUSB*` y `/dev/ttyACM*`,
conecta a 115200 baudios por defecto y recuerda puerto y velocidad en
`settings.json`.

Botones de detección pasiva: `scanap`, `list -a`, `stopscan`,
`sniffdeauth` (tramas de desautenticación contra tu red), `sniffesp`
(otros ESP/Marauder cercanos), `blescan`, `help`, y actividad por canal
(`channel N` + `packetcount`; compara 1, 6 y 11). Incluye terminal en
vivo, caja de comando libre para el resto de la CLI de tu placa y
guardado del registro a archivo.

Si el puerto no abre en Ubuntu, suele ser permisos:
`sudo usermod -aG dialout $USER` y vuelve a iniciar sesión.
