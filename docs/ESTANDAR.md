# El estándar: lo que el servidor comprueba en cada app

Cada vez que el servidor pone una versión de una app de tipo `servidor` (botón
**Poner**, **Pasar a PRO** o la API), primero espera a que responda `version/` y
luego comprueba, desde la entrada del entorno y tal como la ve un usuario:

| Comprobación | Qué tiene que pasar |
|---|---|
| `version` | `<ruta>/version/` (o el camino de `version` del manifiesto) da 200 con JSON `{"version": "..."}`, y esa versión es la que se acaba de poner |
| `cabeceras` | esa respuesta lleva `X-Content-Type-Options: nosniff` y además `X-Frame-Options` o `frame-ancestors` en `Content-Security-Policy` |
| `salud` | `<ruta>/api/health` da **siempre** 200 con JSON `{"ok": true/false, ...}`; con `ok: false` cuenta como fallo (por ejemplo, sin base de datos) |
| `prefijo` | la portada `<ruta>/` responde (vale un 401/403 o una redirección al login) y, si es HTML, no enlaza con rutas absolutas (`src="/..."`, `href="/..."`), que se rompen bajo `/<ruta>/` |

Lo que no se puede preguntar (la entrada no llega, la portada redirige fuera) no cuenta
como fallo: sale como «sin comprobar».

## Aviso o bloqueo

- `"estandar": "aviso"` (lo normal, y lo que tienen las apps de antes): la versión se
  queda aunque falle algo, y su tarjeta en Ajustes dice **⚠ No cumple el estándar: …**.
- `"estandar": "bloqueo"` en el `servidor.json` de la app: si falla algo, la versión no
  se queda y vuelve la de antes, igual que cuando no responde. Es lo que llevan las apps nuevas.
- `ESTANDAR=bloqueo` en `servidor.env` lo exige a todas, cuando ya cumplan.

El resultado se guarda en `apps/<id>/<ENT>/estandar.json` y sale en el catálogo
(`estandar_estado`). El detalle de cada comprobación se ve al pasar el ratón por la línea
de la tarjeta.

## Probarlo antes de desplegar

La misma comprobación, contra cualquier URL (la app en local, un `docker run` en su CI…):

```bash
python3 servidor.py verificar http://localhost:8000/ [versión esperada]
```

Sale con 0 si cumple, 1 si incumple algo y 2 si no llega a la app. Solo usa la
biblioteca estándar de Python: se puede descargar `servidor.py` en el CI de una app y
ejecutarlo sin instalar nada.
