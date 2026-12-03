# AI Factory

Consola web local para convertir un issue de un proyecto Git en un cambio revisable. Cada proyecto tiene su propia ficha, cola de issues, historial de ejecuciones. Los modelos, roles y GitHub se configuran en Ajustes y se comparten entre proyectos.

## Inicio rápido

Requisitos: Python 3.10 o superior y Git. GitHub CLI (`gh`) es opcional y habilita la conexión, el listado y la importación de repositorios desde GitHub.

```bash
git clone https://github.com/AnonymousWebHacker/ai_factory.git
cd ai_factory
python3 ai_factory.py
```

Abre [http://127.0.0.1:8765](http://127.0.0.1:8765). En **Proyectos** puedes abrir, crear o importar un repositorio y volver a los diez proyectos abiertos más recientemente en ese navegador.

Para limitar el selector a una carpeta específica, usa `python3 ai_factory.py --projects-root /ruta/a/proyectos`. El puerto se cambia con `--port`.

## Trabajar en un proyecto

1. Abre, crea o importa un repositorio desde **Proyectos**. El botón **+** vuelve a la vista general para abrir, crear o importar otro proyecto. Las pestañas superiores permiten cambiar entre proyectos abiertos.
2. Al abrir un proyecto verás la vista previa de su README versionado. En **Ajustes del proyecto**, guarda su propósito, explica su contexto y alcance en texto libre e indica opcionalmente el comando de pruebas.
3. En **Ajustes → Modelos**, configura perfiles compatibles con Chat Completions mediante URL base, ID del modelo y token si corresponde. En **Ajustes → Roles**, asigna los modelos globales.
4. Crea un issue y selecciona **Enviar a la fábrica**. Cada repositorio procesa sus ejecuciones en orden. La fábrica selecciona el contexto versionado relevante, genera la especificación, construye el cambio en un worktree aislado y reúne las revisiones del diff.
5. En **Ejecuciones**, verifica el diff, las pruebas y los hallazgos antes de aprobar. La aprobación crea un commit en una rama `factory/*`. Puedes publicar esa rama en GitHub con GitHub CLI o con un token de acceso personal. El cierre del issue es manual. En **Ajustes → General** puedes habilitar el push automático después de aprobar, si GitHub CLI está conectado.

El botón superior de sol o luna permite cambiar el tema claro u oscuro. Los issues en curso tienen un borde verde neón. Las ejecuciones aprobadas llevan un punto verde y las rechazadas, uno rojo, y las pendientes de aprobación, uno naranja.

## Datos y alcance

La aplicación escucha en la interfaz local. SQLite conserva fichas, issues e historial en `.factory-demo/`, junto con los worktrees. El navegador recuerda perfiles y asignaciones sin guardar los tokens. Los modelos remotos reciben el contexto seleccionado para su rol. El comando de pruebas se ejecuta con los permisos del usuario local.

El flujo puede incorporar `AGENTS.md` del repositorio. La instalación de rsc-harness, la conexión con rsc-brain y la apertura de pull requests desde la interfaz están pendientes. La revisión de UI analiza el código, sin abrir un navegador.
