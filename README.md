# Control TV

Control remoto web para una TV con Android TV. Solo funciona dentro del mismo Wi-Fi que la TV.

- **Página:** https://atr-apps.github.io/ATR-TVCONTROL-APP/
- **Puente:** `server.py` corre dentro de la TV (en Termux). Recibe las órdenes del control y las pasa a Android por ADB, conectándose a la propia TV.

## Cómo funciona

```
Teléfono (esta página) ──Wi-Fi──> Puente en la TV (puerto 8765) ──ADB──> Android TV
```

- Las teclas se inyectan directo en el teclado virtual del sistema, así que responden casi al instante.
- El puente solo acepta clientes con IP privada y pide un PIN de 6 dígitos.
- Solo ejecuta acciones de una lista fija (teclas, abrir 4 apps, escribir texto); nunca comandos arbitrarios.

## Instalación en la TV

1. Activa la Depuración USB en la TV (Opciones de desarrollador).
2. Instala Termux y Termux:Boot (F-Droid).
3. En Termux:
   ```sh
   curl -fsSL https://atr-apps.github.io/ATR-TVCONTROL-APP/setup.sh -o setup.sh && bash setup.sh
   ```
4. Acepta en la TV el aviso de depuración ("Permitir siempre"). El script muestra el PIN.

Para actualizar, vuelve a correr `bash setup.sh`; el PIN se conserva.

## Uso

- **Android (Chrome):** abre la página de GitHub Pages, acepta el permiso de "dispositivos de tu red local" e instálala (menú > Instalar app).
- **iPhone:** abre `http://IP-DE-LA-TV:8765` en Safari y agrégala a la pantalla de inicio (Safari no permite que una página HTTPS hable con equipos de la red local). La app instalada pide el PIN una vez.

## Conexión

- El PIN y la IP quedan guardados en el teléfono; un corte de conexión no los borra.
- La app se reconecta sola. En Android, si la TV cambió de IP o de red, la busca y guarda la nueva (hasta ~20 s por red).
- En iPhone la app depende de la IP con que se instaló: reserva esa IP para la TV en el router (DHCP estático).
- Si aparece "Sin conexión" con la TV encendida, el puente está cerrado: abre Termux en la TV.
- El firmware de TCL fuerza el cierre de Termux. Un vigilante (`tvc-guard.sh`, lanzado por ADB fuera de Termux) lo vuelve a abrir en unos 30 s. No sobrevive a un reinicio completo de la TV: si después de uno no conecta, abre Termux una vez.
