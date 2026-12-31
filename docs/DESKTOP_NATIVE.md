# Raptor Desktop Nativo (Tauri 2 + Pixi) — Guía de Validación

Guía práctica para instalar, ejecutar y validar la app de escritorio nativa (`desktop/`) y el entorno Python administrado con `pixi` en **Horus (Windows 11)** y **Apolo (Arch Linux)** sin depender de Docker.

---

## 1. Requisitos previos e instalación de `pixi`

### Windows 11 (`Horus`)

1. Instalar **Pixi** desde PowerShell (sin privilegios de administrador):
   ```powershell
   irm https://pixi.sh/install.ps1 | iex
   ```
   Cierra y vuelve a abrir PowerShell para que `%USERPROFILE%\.pixi\bin` quede en `PATH`.
2. Para compilar la app nativa desde fuente:
   - **Rust** (`rustup` con toolchain MSVC `x86_64-pc-windows-msvc`) + **Build Tools for Visual Studio** (C++ Desktop).
   - **WebView2 Runtime** (incluido por defecto en Windows 11).
   - Opcional CLI de Tauri: `cargo install tauri-cli --version "^2"`.

### Arch Linux (`Apolo`)

1. Instalar **Pixi**:
   ```bash
   curl -fsSL https://pixi.sh/install.sh | sh
   ```
2. Dependencias de sistema para Tauri 2 (si no están presentes):
   ```bash
   sudo pacman -S --needed webkit2gtk-4.1 gtk3 librsvg base-devel
   ```
3. Rust (`rustc`/`cargo`) y opcionalmente `cargo install tauri-cli --version "^2"`.

---

## 2. Verificación rápida por CLI (`doctor` y `webapp`)

Desde la raíz del repositorio:

```bash
# 1. Diagnóstico del entorno (Python, GDAL, Zenith 2.5D, ODM, DJI Thermal SDK)
pixi run doctor

# 2. Probar el servidor web local en modo nativo directamente
pixi run webapp
```

---

## 3. Ejecutar la app nativa de escritorio (`desktop/`)

La shell Tauri resuelve el entorno Python de forma determinista (sin caer a un Python del sistema roto) en este orden:

1. Variable de entorno `RAPTOR_PYTHON` (override explícito para desarrollo o pruebas).
2. Runtime embebido junto al ejecutable (`runtime/python.exe`, `runtime/bin/python` o `.pixi/envs/default/...`).
3. `pixi` (`PATH`, `~/.pixi/bin/pixi` o `%USERPROFILE%\.pixi\bin\pixi.exe`) con `--manifest-path <repo>/pixi.toml`.

### Arrancar en desarrollo

```bash
# Con tauri-cli instalado:
cd desktop
cargo tauri dev

# O directamente con Cargo (sin tauri-cli):
cargo run --manifest-path desktop/src-tauri/Cargo.toml
```

Con un Python específico (override):

```bash
# Linux
RAPTOR_PYTHON=/ruta/a/env/bin/python cargo run --manifest-path desktop/src-tauri/Cargo.toml
```

```powershell
# Windows (PowerShell)
$env:RAPTOR_PYTHON = "D:\envs\raptor\python.exe"
cargo run --manifest-path desktop\src-tauri\Cargo.toml
```

---

## 4. Prueba del modo `2.5d` (`Zenith`)

El modo rápido `2.5d` (ortomosaico nadir rápido sobre DEM / motor Zenith) permite validar la pila completa sin instalar ODM todavía:

1. Si necesitas compilar `zenith.exe` desde el repositorio hermano `../zenith`:
   ```powershell
   cd ..\zenith
   cargo build --release
   copy target\release\zenith.exe ..\raptor\zenith.exe
   ```
   (Raptor también detecta `..\zenith\target\release\zenith.exe` automáticamente y respeta `ZENITH_BIN`).
2. Verifica con `pixi run doctor` que GDAL y el ejecutable/dependencias de `Zenith` estén en verde.
3. En la app nativa (o `pixi run webapp`):
   - Crea o abre una misión de prueba.
   - Selecciona carpeta local con el diálogo nativo (`pick_directory`).
   - Elige modo **`2.5d` (`Zenith`)** y lanza el procesamiento.
   - Confirma que genera el ortomosaico, los tiles del geovisor y que el botón para abrir resultados abre el explorador de archivos del sistema (`open_in_file_manager`).

---

## 5. Colocación opcional del DJI Thermal SDK en Windows (`Horus`)

El repositorio incluye los binarios Linux en `dji_thermal_sdk/utility/bin/linux/release_x64/`. En Windows, si procesas imágenes térmicas radiométricas R-JPEG (`H20T`, `M3T`, `M30T`, `H30T`):

1. Descarga el **DJI Thermal SDK** oficial desde:
   `https://www.dji.com/downloads/softwares/dji-thermal-sdk`
2. Extrae los binarios de `utility/bin/windows/release_x64/` dentro del repositorio respetando exactamente esta ruta:
   ```text
   dji_thermal_sdk/
     utility/
       bin/
         windows/
           release_x64/
             dji_irp.exe
             libdirp.dll
             libv_dirp.dll
             libv_girp.dll
             libv_hirp.dll
             libv_iirp.dll
             libv_cirp.dll
             libv_list.ini
             (+ demás DLLs incluidas en release_x64 del SDK)
   ```
3. Ejecuta `pixi run doctor` y confirma que detecta `dji_irp.exe` en Windows.

---

## 6. Instalación de OpenDroneMap (`ODM_Setup_3.6.2.exe`) en disco secundario (`D:\ODM`)

Para reconstrucción fotogramétrica 3D completa en Windows sin Docker:

1. Descarga **`ODM_Setup_3.6.2.exe`** desde:
   `https://github.com/OpenDroneMap/ODM/releases`
2. Ejecuta el instalador y selecciona un disco secundario con espacio libre suficiente para evitar saturar `C:`, por ejemplo:
   ```text
   D:\ODM
   ```
   (Evita rutas con espacios o acentos).
3. Raptor detecta automáticamente `C:\ODM`, `D:\ODM` y `E:\ODM`. Si instalas en otra ruta, configúrala en `config.json` (`odm_native_path`) o con `RAPTOR_ODM_DIR`:
   ```powershell
   # Sesión actual
   $env:RAPTOR_ODM_DIR = "D:\ODM"

   # Permanente para el usuario en Windows
   setx RAPTOR_ODM_DIR "D:\ODM"
   ```
4. Verifica con `pixi run doctor` que ODM 3.6.2 queda detectado antes de lanzar una misión 3D.

---

## 7. Lista de verificación rápida (Horus & Apolo)

| Prueba | Qué verificar |
| :--- | :--- |
| **Instancia única** | Abrir un segundo `raptor-desktop` enfoca la ventana ya abierta y no levanta un segundo proceso Python. |
| **Arranque sin carrera de puerto** | El backend escucha en `127.0.0.1:<puerto_aleatorio>`, valida `token_sha256` + `/api/system/health` con `X-Raptor-Token` y navega automáticamente desde `desktop/dist/index.html`. |
| **Sin runtime disponible** | Con `RAPTOR_PYTHON=/no/existe`, la app no crashea: muestra el panel de diagnóstico y el botón **Reintentar**. |
| **Cierre seguro con misión activa** | Con una misión corriendo, pulsar `X` muestra el diálogo nativo *"Hay una misión en procesamiento. ¿Deseas cancelarla y cerrar Raptor?"*. Cancelar mantiene la app abierta; confirmar detiene el backend y cierra. |
| **Cero huérfanos en Windows** | Al cerrar la app o terminarla desde el Administrador de Tareas, el Win32 Job Object (`KILL_ON_JOB_CLOSE`) finaliza `python.exe`, `uvicorn`, `pipeline.py` y procesos hijos de ODM sin dejar procesos colgados. |
| **IPC seguro** | `pick_directory` abre diálogo nativo; `open_in_file_manager` abre rutas locales y rechaza rutas UNC (`\\...`) o URLs; `get_desktop_info` devuelve versión, OS y puerto activo. |
| **Tests Rust locales** | `cargo check` y `cargo test` en `desktop/src-tauri/` terminan con `exit 0`. |
