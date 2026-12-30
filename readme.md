#  GOES-19 Widget de Escritorio - Cono Sur de América

Widget de escritorio interactivo y ligero para Windows (compatible con Linux) que muestra imágenes satelitales **Full Disk** en tiempo real del satélite **GOES-19 (GOES-East)** reproyectadas a Mercator sobre un mapa interactivo, junto con **clima local en tiempo real** y **alertas meteorológicas oficiales** (SMN Argentina y NWS EE. UU.).

![](https://i.imgur.com/u03vdTc.gif)

![build: in progress](https://img.shields.io/badge/build-in_progress-2ea043)
---

##  Características y Funciones Principales

###  Imágenes Satelitales GOES-19 (NOAA/NESDIS)
* **Bandas espectrales:**
  * **IR · B13** (Infrarrojo limpio de onda larga).
  * **VA Alto · B08** (Vapor de agua en niveles altos).
  * **VA Medio · B09** (Vapor de agua en niveles medios).
  * **VA Bajo · B10** (Vapor de agua en niveles bajos).
* **Reproyección precisa a Mercator (`EPSG:3857`):** Transformación geométrica basada en las constantes oficiales ABI Fixed Grid del satélite GOES-19 (PUG NOAA/NESDIS), con tablas de búsqueda (LUT) en caché y procesamiento por bloques mediante NumPy para bajo consumo de memoria.
* **Selección de calidad:**
  * **Alta:** Descarga `5424 px` y reproyecta a `1280 px` de ancho.
  * **Rápida:** Descarga `1808 px` y reproyecta a `960 px` de ancho.
* **Caché local inteligente:** Servidor HTTP local en `127.0.0.1` con soporte `ETag` / `If-Modified-Since` para evitar descargas innecesarias y conservar los últimos cuadros disponibles en disco (`cache_v3/`).
* **Calibración y ajuste fino:** Controles de desplazamiento en Latitud y Longitud (`±0.02°` y `±0.1°`) con valor calibrado preestablecido (`+0.26°` en longitud) y botón de reinicio a `0.00°`.
![](https://i.imgur.com/yb2gdjz.jpeg)

###  Reproductor
* **Control rápido de opacidad:** Deslizador en la barra inferior para ajustar la transparencia de la capa satelital.
* **Cantidad de cuadros y actualización configurables:** Preajustes de `6`, `12`, `24` o `36` imágenes (o valor personalizado de `2` a `48`) y refresco automático cada `10`, `15`, `30` o `60` minutos (o personalizado de `5` a `240` min).
* **Caché LRU de cuadros procesados en Canvas:** El recorte de fondo transparente se calcula una sola vez por cuadro (y se precarga en segundo plano).
 ![](https://i.imgur.com/KqawzR3.gif)

### Composición Visual
* **5 mapas base seleccionables:**
  * **Calles** (Esri World Street Map)
  * **Oscuro** (Esri World Dark Gray Base — *predeterminado*)
  * **Satélite** (Esri World Imagery)
  * **IGN** (Argenmap — Instituto Geográfico Nacional)
  * **IGN Osc.** (Argenmap Oscuro — IGN)
* **Modo de mezcla y recorte de fondo:**
  * **Mezcla:** `Normal` o `Pantalla`.
  * **Quitar fondo automático:** Elimina el fondo oscuro/gris del satélite para mostrar únicamente la nubosidad, con controles en tiempo real de **Corte** (`20–220`) y **Suavizado** (`10–90`).
* **Opacidad**.
  
![](https://i.imgur.com/p5wKdoW.jpeg)

### Alertas Meteorológicas
* **Ubicación automática o personalizada:** Detecta la ubicación local por IP al iniciar y permite buscar cualquier ciudad del mundo desde **Clima**.
* **Alertas meteorológicas oficiales:** Al hacer clic en la temperatura se despliega un panel con las alertas vigentes para la zona local, clasificadas por nivel (**Amarillo**, **Naranja**, **Rojo**), área afectada, vencimiento, descripción e instrucciones:
  * **Argentina:** Feed CAP oficial del Servicio Meteorológico Nacional (**SMN**), con descarga en paralelo de archivos XML CAP y verificación por polígono geográfico, radio circular y nombre de área.
  * API oficial de alertas activas del National Weather Service (**NWS / NOAA**).

![](https://i.imgur.com/jYKb1CE.jpeg)

### Interfaz
* **Interfaz adaptable**.
* **Personalización total de colores:** Podés elegir el **Color de acento** y el **Color de paneles** usando el selector de color nativo del sistema o ingresando el código hexadecimal (`#RRGGBB`), con 6 paletas predefinidas y ajuste automático de contraste de texto.
* **Ventana sin bordes con esquinas redondeadas:** Utiliza DWM nativo en Windows 11.
* **Fijado al escritorio / Flotante:** Alterna entre mantener el widget siempre abajo (fijado al fondo del escritorio) o siempre visible encima de las demás ventanas.
* **Inicio con el sistema:** Opción desactivada por defecto en **Ajustes** (en Windows usa el registro de usuario `HKCU\...\Run` con `pythonw.exe`; en Linux genera una entrada `.desktop` en `~/.config/autostart/`).



---

## (Primer Arranque)

*(Al ejecutarse como script `.py`, `config.json` y `cache_v3/` se guardan en la carpeta del script. Al ejecutarse como `.exe`, se almacenan en `%LOCALAPPDATA%\GOES19DesktopWidget\` en Windows o `~/.local/share/goes19-widget/` en Linux.)*

---

## Instalación

### Requisitos
* Python 3.10 o superior
* Conexión a internet

### Pasos
```bash
git clone https://github.com/crysuchi/GOES19-Widget.git
cd GOES19-Widget
pip install PyQt6 PyQt6-WebEngine requests numpy Pillow certifi
python goes19_widget.py
```

### Compilar ejecutable (Windows)
Se recomienda el modo carpeta (`--onedir`) para un arranque rápido con `PyQt6-WebEngine`:

```powershell
python -m venv venv_build
.\venv_build\Scripts\activate
pip install --upgrade pip pyinstaller PyQt6 PyQt6-WebEngine requests numpy Pillow certifi

python -m PyInstaller --noconfirm --clean --onedir --windowed `
  --name "GOES19Widget" `
  --collect-data certifi `
  --hidden-import PyQt6.QtWebChannel `
  --exclude-module tkinter `
  --exclude-module unittest `
  goes19_widget.py
```

---

##  FAQ

* **No se muestran errores en consola al usar el `.exe`:** Cualquier excepción no capturada se registra en `%LOCALAPPDATA%\GOES19DesktopWidget\error.log`.
* **¿Dónde se guarda la configuración y la caché?**
  * Ejecutando `.py`: en la misma carpeta de `goes19_widget.py`.
  * Ejecutando `.exe`: en `%LOCALAPPDATA%\GOES19DesktopWidget\`.

---

## Recursos

### Librerías / Frameworks
* **[Python](https://www.python.org/)** — Lenguaje base del proyecto.
* **[PyQt6](https://riverbankcomputing.com/software/pyqt/)** y **[PyQt6-WebEngine](https://pypi.org/project/PyQt6-WebEngine/)** — Interfaz de escritorio, comunicación JS↔Python (`QWebChannel`) y motor Chromium embebido.
* **[Leaflet 1.9.4](https://leafletjs.com/)** — Motor de mapas interactivos en el frontend.
* **[NumPy](https://numpy.org/)** — Cálculos vectorizados y reproyección geográfica ABI → Mercator.
* **[Pillow (PIL)](https://python-pillow.org/)** — Decodificación, recorte y codificación JPEG de imágenes satelitales.
* **[Requests](https://requests.readthedocs.io/)** — Cliente HTTP para APIs, descargas satelitales y feeds CAP.
* **[Certifi](https://github.com/certifi/python-certifi)** — Paquete de certificados TLS/SSL raíz para conexiones HTTPS en el ejecutable.
* **[PyInstaller](https://pyinstaller.org/)** — Empaquetado a ejecutable independiente para Windows.

### Datos Satelitales, Clima y Alertas
* **[NOAA / NESDIS — GOES-19 (GOES-East) ABI Full Disk](https://www.star.nesdis.noaa.gov/GOES/fulldisk.php?sat=G19)** — Imágenes satelitales infrarrojas y de vapor de agua (`cdn.star.nesdis.noaa.gov`).
* **[Open-Meteo Weather API & Geocoding API](https://open-meteo.com/)** — Temperatura actual, código meteorológico WMO y búsqueda de ciudades (sin clave API).
* **[Servicio Meteorológico Nacional (SMN) — Argentina](https://www.smn.gob.ar/alertas)** — Feed público de alertas meteorológicas en formato CAP (`ssl.smn.gob.ar/CAP/AR.php`).
* **[National Weather Service (NWS / NOAA) — Estados Unidos](https://www.weather.gov/documentation/services-web-api)** — API pública de alertas activas (`api.weather.gov/alerts/active`).

### Mapas Base y Etiquetas
* **[Esri ArcGIS Online](https://www.arcgis.com/)** — Capas base *World Street Map*, *World Dark Gray Base*, *World Imagery* y capas de referencia/etiquetas (*World Boundaries and Places* / *World Dark Gray Reference*).
* **[IGN Argentina — Argenmap](https://www.ign.gob.ar/NuestrasActividades/InformacionGeoespacial/ServiciosOGC)** — Capas base *Argenmap* y *Argenmap Oscuro* (`wms.ign.gob.ar`).

### Geolocalización IP (Ubicación automática)
* **[ipwho.is](https://ipwho.is/)** — Detección automática principal de coordenadas por IP.
* **[ip-api.com](https://ip-api.com/)** — Servicio de respaldo para geolocalización automática por IP.

---
