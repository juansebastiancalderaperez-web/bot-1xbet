---
description: Aplica siempre que se vaya a ejecutar comandos en la terminal del
  proyecto bot-1xbet.
alwaysApply: true
---

En este proyecto, ejecuta siempre los comandos de terminal de UNO EN UNO. Está prohibido usar `&&`, `;`, `||` o pipes (`|`) para encadenar comandos; cada llamada a la terminal debe contener un único comando.

Invoca siempre el intérprete del entorno virtual de forma explícita: `.venv/bin/python` (nunca `python3` del sistema, que no tiene `python-dotenv` instalado).

Si necesitas ejecutar varios comandos (p. ej. validar todos los módulos o comparar varias ejecuciones), emite una llamada de terminal separada por cada uno en lugar de agruparlos.