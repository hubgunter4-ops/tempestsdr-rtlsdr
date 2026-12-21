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
  archivo IQ; inicia/detiene `rtl_sdr` con barra de progreso. Con
  **⚡ Automatizar captura** hace todo el flujo solo (ver abajo).
- **📺 En vivo** — reconstrucción continua tipo video desde el flujo IQ:
  detecta el dongle, busca el mejor armónico y la imagen se actualiza sola
  (~2 imágenes/s) mientras la pantalla cambia; foto con 📸. Con
  **🔍 Escanear armónicos** ves la lista de canales con su puntaje y
  seleccionas cuál mirar en vivo; con el video corriendo, seleccionar
  otro canal lo cambia sin detener la sesión.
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

## Automatización completa (un clic / un comando)

En el panel, botón **⚡ Automatizar captura**; o por terminal:

```
python3 tempest_auto.py --mode 1920x1080@60 --duration 20
python3 tempest_auto.py --detect-only     # solo verifica el dongle
```

El flujo automático:

1. **Detecta el dongle** antes de capturar (`rtl_test` si está junto a
   `rtl_sdr` o en el PATH; si no, una microcaptura de verificación). Si no
   hay dongle, o está ocupado por SDR++/GQRX, se detiene con el motivo.
   El botón **🔍 Detectar dongle** hace solo esta comprobación. Si el
   `rtl_sdr` configurado ni arranca —típico: `undefined symbol:
   rtlsdr_set_dithering` en `/usr/local/bin` por biblioteca desparejada—
   cae automáticamente al de `/usr/bin` y guarda esa ruta como oficial.
2. **Calcula los armónicos** del modo y descarta los que caen en bandas
   ruidosas (FM, TV UHF, celular); el fundamental queda de último recurso.
3. **Sonda corta en cada armónico** (1 s por defecto) y puntúa cada una
   buscando la raya espectral de la tasa de línea en la señal demodulada:
   ruido blanco ≈ 10 dB, emanación débil ≥ 16 dB.
4. **Captura larga en el mejor armónico.** Si todos puntúan débil
   (< 13 dB) se detiene antes de gastar la captura larga y te dice qué
   ajustar (antena al cable HDMI, imagen quieta de alto contraste), salvo
   que actives «continuar aunque la señal sea débil».
5. **Reconstruye la imagen** y la muestra en el panel Reconstrucción.

Cada corrida crea su carpeta `tempest-auto-<fecha>/` en la carpeta de
salida con la captura IQ, el PNG y `sesion.json` (dongle, puntaje de cada
armónico, elegido y parámetros). Nunca sobrescribe sesiones anteriores.
Las sondas IQ se borran al puntuarlas salvo que marques conservarlas.
«■ Detener» cancela en cualquier paso. Opciones: `--probe-seconds`,
`--max-harmonics`, `--gain`, `--fs`, `--frames`, `--invert`, `--no-recon`,
`--keep-probes`, `--force-weak`, `--device`.

## En vivo (video continuo)

Módulo **📺 En vivo** del panel, o:

```
python3 tempest_live.py --mode 1920x1080@60
python3 tempest_live.py --scan-only        # lista canales con puntaje
python3 tempest_live.py --harmonic 3       # ver el canal x3 del escaneo
python3 tempest_live.py --synthetic --seconds 30   # sin hardware
```

**Selección de canal desde el escaneo:** en el panel, **🔍 Escanear
armónicos** sondea cada canal y llena la lista (canal, frecuencia,
puntaje; ★ = mejor, débil < 13 dB, errores al final). Selecciona una
fila y pulsa **📺 Ver en vivo en canal seleccionado** —o doble clic— y
el video arranca en ese canal, aunque no sea el mejor ni supere el
umbral: la selección manual manda. Con el video ya corriendo, la lista
queda visible (● = canal en vivo) y seleccionar otro canal lo
resintoniza al momento sin detener la sesión; solo se reinicia
`rtl_sdr` y se vacía la ventana. Para **reescanear** sí hay que detener
el vivo primero, porque el dongle está ocupado con el flujo.

`rtl_sdr` entrega IQ en flujo continuo y cada ~0.4 s se reconstruye la
imagen desde la ventana deslizante de los últimos 2 s. No son imágenes
sueltas: la pantalla se mueve en el panel. **Cuadros/imagen** manda en el
compromiso: 45 por defecto (menos ruido, algo de estela); baja a 10–20
para más viveza con más ruido. Al arrancar detecta el dongle (con el
mismo fallback `/usr/local/bin` → `/usr/bin`) y, si está marcado, barre
los armónicos con sondas y sintoniza solo el mejor. La resolución
horizontal sigue siendo la del RTL-SDR (~31 px efectivos a 1080p): se ve
la estructura y el texto enorme moviéndose, no texto normal.

## Procedimiento manual (línea de comandos)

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
- `tempest_auto.py` — automatización completa: detección de dongle, sondas
  por armónico con puntuación, captura en el mejor y reconstrucción.
- `tempest_live.py` — reconstrucción en vivo continua desde el flujo IQ.
- `tests/test_tempest_auto.py` — pruebas sin hardware
  (`python3 -m unittest discover -s tests -v`, incluye el en vivo).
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
