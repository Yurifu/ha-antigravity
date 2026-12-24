# Antigravity Web para Home Assistant OS

Add-on (app) liviano integrado en la **barra lateral de Home Assistant (Ingress)** para usar **Google Antigravity CLI (`agy`)** con:

- **Login oficial de Google** (tu suscripción Gemini, sin API Key ni AI Studio).
- **Interfaz web tipo chat** (sin atajos raros de terminal; `Ctrl+C` y `Ctrl+V` funcionan normal).
- **Soporte de fotos y archivos**: pega capturas con `Ctrl+V`, arrastra y suelta o usa el botón 📎.
- **Acceso completo a Home Assistant**: `/config` (rw), `share`, `media`, `ssl`, `backup`, `addons` y API del Supervisor (`SUPERVISOR_TOKEN`).
- **Base Debian Bookworm** (`glibc` ≥ 2.36) compatible con `agy` en **`amd64`** y **`aarch64`**.
- **Persistencia en `/data`**: tu sesión de Google, historial de chats y archivos adjuntos sobreviven a reinicios y actualizaciones.

---

## Instalación en Home Assistant OS (VirtualBox / Linux Mint)

### Opción 1: Add-on local (más rápida para probar)
1. Si aún no lo tienes, instala el add-on oficial **Samba share** (o **Terminal & SSH**) en tu Home Assistant.
2. Copia la carpeta `antigravity_web` dentro de la carpeta **`/addons/`** de tu Home Assistant:
   ```text
   /addons/antigravity_web/
   ```
   *(Desde Linux Mint también puedes usar `scp -r antigravity_web root@IP_DE_HA:/addons/` si tienes SSH habilitado).*
3. En Home Assistant ve a **Ajustes → Complementos (Apps) → Tienda de complementos**.
4. Pulsa el menú de los tres puntos (**⋮**) arriba a la derecha → **Buscar actualizaciones**.
5. En la sección **Complementos locales (Local add-ons)** aparecerá **Antigravity Web**.
6. Pulsa **Instalar** (tardará unos minutos la primera vez porque construye la imagen Debian e instala `agy` CLI).
7. Activa **Mostrar en la barra lateral** y pulsa **Iniciar**.

### Opción 2: Repositorio de GitHub
1. Sube el contenido de esta carpeta (incluyendo `repository.json` y `antigravity_web/`) a un repositorio de GitHub.
2. En **Ajustes → Complementos → Tienda → ⋮ → Repositorios**, pega la URL de tu repo.

---

## Primer login oficial de Google (sin AI Studio)
1. Abre **Antigravity** desde la barra lateral de Home Assistant.
2. Pulsa **Gestionar cuenta Google** (o **🔑 Cuenta** arriba a la derecha).
3. Pulsa **Iniciar login**.
4. Si `agy` muestra el selector de autenticación, pulsa **Enviar "1" (Google OAuth)**.
5. Aparecerá el botón **Abrir página de Google Login**: ábrelo en tu navegador, inicia sesión con tu cuenta de Google y copia el código de verificación.
6. Pega el código en la caja de texto del modal y pulsa **Enviar**.
7. Cierra el modal — las credenciales quedan guardadas en `/data/.gemini`.

---

## Opciones de configuración del add-on
| Opción | Por defecto | Descripción |
|---|---|---|
| `workspace_dir` | `/config` | Carpeta donde trabaja `agy` por defecto. |
| `model` | `""` | Modelo opcional (si se deja vacío, usa el default de `agy`). |
| `permission_mode` | `default` | `default` o `auto-approve` (añade `--dangerously-skip-permissions`). |
| `max_upload_mb` | `15` | Tamaño máximo por archivo/imagen subida. |
| `log_level` | `info` | Nivel de logs del servidor web. |
