# Propuestas de upstreaming para la arquitectura B+

Este documento recoge las propuestas a BerriAI/litellm que permitirían borrar código del fork en ficheros upstream. Solo documenta: ninguna PR se abre upstream sin un encargo expreso. Complementa `FORK_LEDGER.md`, que dice qué hace cada parche y dónde debería acabar, con el qué pedir a upstream y cuánto se ahorraría

Las secciones "Problema en términos upstream" y "API o fix mínimo" están escritas para poder copiarse en una issue o PR upstream. No mencionan clientes, empresas ni el uso privado del fork. Las demás secciones son internas

## Datos y método

| Concepto | Valor |
|---|---|
| Merge-base upstream del fork (`U`) | `1d82811158ec05a37fb9d7a5856ef620cbfe8463` |
| Rama medida | `litellm_bplus` en `439b8475f3` |
| Upstream consultado | `upstream/main` en `9dd5f047` |
| Líneas del fork | `git diff --numstat U HEAD`, añadidas/borradas por fichero |
| Colisión | merges reproducidos del 03/11 al 11/12 (39, sin el 13/11) en los que upstream tocó un fichero que el fork tiene parcheado, de `datos/cc.tsv` de la auditoría del 11/12. Es la métrica de `INFORME.md`; para los hubs coincide con sus cifras (`proxy/utils.py` 34, `common_request_processing.py` 33, `_types.py` 31 a 32) |
| Conflictos reales | ficheros en conflicto en esos 39 merges, 668 en total, de `datos-alternativas/replay.json` |

Un parche solo deja de colisionar cuando el fichero vuelve a los bytes de upstream. Si una propuesta borra unos hunks pero el fichero conserva otros, reduce la probabilidad de conflicto pero no la colisión. Por eso cada propuesta indica qué ficheros vuelven a bytes de upstream y cuáles conservan otros parches

## Orden por ahorro esperado

Ordenadas por la colisión acumulada de los ficheros upstream de los que la propuesta borra código del fork

| # | Propuesta | Ficheros upstream afectados (colisión de 39, conflictos de 668) | Colisión acumulada | Conflictos reales | Ficheros que vuelven a bytes upstream | Aceptación esperada |
|---|---|---|---|---|---|---|
| 1 | Petición sin plaza en el limitador | `proxy/utils.py` (34, 2), `common_request_processing.py` (33, 1), `_types.py` (32, 2), `hooks/parallel_request_limiter.py` (6, 4) | 105 | 9 | ninguno solo; `proxy/utils.py` casi, junto con higiene | media |
| 2 | Helper SSE de error y registro de mapeadores de excepciones | `common_request_processing.py` (33, 1), `response_api_endpoints/endpoints.py` (14, 2) | 47 | 3 | ninguno | media |
| 3 | Contribución a `LAZY_FEATURES` y a `openai_routes` | `_types.py` (32, 2), `_lazy_features.py` (10, 1), `tests/unit/proxy/test__lazy_features.py` (2, 0) | 44 | 3 | `_lazy_features.py` y su test, junto con higiene | media |
| 4 | Fix de datos de las filas gpt-image-2.5 | `get_model_cost_map.py` (12, 5), `tests/unit/litellm_core_utils/test_get_model_cost_map.py` (6, 1) | 18 | 6 | los dos | alta |
| 5 | Resolver de credenciales por deployment para ChatGPT | `llms/chatgpt/authenticator.py` (1, 1) | 1 | 1 | el fichero | baja, y prioridad baja |
| 6 | Entradas del ledger con target `upstream` | 391 ficheros | 1.922 | 267 | depende de cada fix | variable |

La 6 no es una propuesta sino un inventario. Su exposición agregada supera a las otras cinco juntas, pero no se ahorra de una vez: cada fichero necesita su propia PR, la clasificación del ledger se hizo por rutas y el repaso del top 10 (sección 6) muestra que buena parte de esos parches no son fixes generales

Secuencia recomendada para abrirlas: la 4 primero, aunque está cuarta en el orden, porque es un fix de datos de una línea por campo, con la mejor relación entre coste y conflictos reales y la mayor probabilidad de aceptación. Después la 1, la 3 y la 2. La 1 y la 2 tocan `common_request_processing.py`; si se aceptan las dos, solo queda allí la rama de cancelación por desconexión de `CodexCapacityRetry` (+6/-2). La 1 y la 3 tocan `_types.py`, que en cualquier caso conserva parches de MCP y de spend logs con target `core`

## 1. Petición que no ocupa plaza en el limitador de peticiones paralelas

### Problema en términos upstream

Algunas conexiones del proxy son secundarias a una llamada ya admitida: por ejemplo, un segundo WebSocket que observa o controla una sesión realtime en curso. Esa conexión debe autenticarse, pasar guardrails y registrarse, pero no debe ocupar otra plaza de `max_parallel_requests` ni contar como una petición más por minuto, porque la llamada a la que se une ya la ocupa. Hoy no hay forma pública de declararlo

`parallel_request_limiter.py` ya tiene el concepto internamente: `_slots_released` devuelve 0 para las filas de tipos de llamada ligados a la conexión (`aresponses_websocket`), para los pass-through WebSocket y para las peticiones que ya liberaron su plaza. Pero el caso no se puede extender desde fuera, y `ProxyLogging.pre_call_hook` sigue ejecutando la admisión de los limitadores

El marcador público para subllamadas internas, `internal_call_origin` en los metadatos de la petición, no sirve: también marca la fila de spend log como interna y cambia los atributos de OTel, es decir, cambia la contabilidad. Lo que hace falta es más estrecho: no tomar plaza y no contar la petición, sin cambiar nada más

### API o fix mínimo

Un parámetro de solo servidor, que nunca se lee del cuerpo de la petición del cliente:

1. `ProxyLogging.pre_call_hook(..., holds_limiter_slot: bool = True)` y el mismo parámetro en `ProxyBaseLLMRequestProcessing.common_processing_pre_call_logic`. Con `False`, `pre_call_hook` omite la admisión de `_PROXY_MaxParallelRequestsHandler`, `_PROXY_MaxParallelRequestsHandler_v3` y `ParallelRequestLimiterNativeLogger`, y ejecuta el resto de callbacks igual
2. El valor se copia a `logging_obj.model_call_details["holds_limiter_slot"]`, de modo que los callbacks de éxito y fallo lo vean
3. `_slots_released` devuelve 0 y `_request_count_for_an_uncounted_minute` devuelve 0 cuando `holds_limiter_slot is False`, igual que hoy para las filas ligadas a la conexión

No cambia el comportamiento por defecto ni el esquema de spend logs

### Código del fork que borraría

| Fichero | Líneas del fork en el fichero | Líneas que se borran |
|---|---|---|
| `litellm/proxy/_types.py` | +10 | +4 (`InternalRequestOrigin`) |
| `litellm/proxy/hooks/parallel_request_limiter.py` | +96/-7 | unas +6/-2 (import y las dos condiciones sobre `InternalRequestOrigin.REALTIME_OBSERVER`) |
| `litellm/proxy/utils.py` | +27/-6 | +21/-1 (campo `internal_realtime_observer` de `_PreCallRun`, el parámetro en las tres firmas de `pre_call_hook`, el filtro de suscriptores y la rama de `_pre_call_start`) |
| `litellm/proxy/common_request_processing.py` | +40/-2 | +7 (parámetro y reenvío de `internal_realtime_observer`) |

Además desaparece la propagación del flag en ficheros propios del fork (`realtime_endpoints/call_sessions.py`, `realtime_endpoints/live.py`), que pasan a usar el parámetro público, y los casos del observador en `tests/unit/proxy/hooks/test_parallel_request_limiter.py` y `tests/unit/proxy/test_proxy_utils_model_creation_and_error_logging.py` se mueven a tests propios. En total, unas 38 líneas añadidas en 4 hubs upstream

Lo que queda en `proxy/utils.py` tras esto son 4 líneas cosméticas (`usedforsecurity=False` y dos `noqa`), con target `hygiene`, y el ensanchado de tipo `MCPPreCallRequestObject | MCPDuringCallRequestObject` (+2/-1). El resto de `parallel_request_limiter.py` (las reservas de adjuntos realtime, unas +90/-5) es otra capacidad y no se borra con esta propuesta

### Riesgos

- Que un cliente consiga activar el flag y salte el límite. El parámetro debe ser solo de argumento Python, sin lectura desde `data`, `metadata` ni cabeceras, y un test debe comprobarlo
- Que una llamada con el flag no libere algo que sí tomó. El flag tiene que decidir tanto la admisión como la liberación; si solo se aplica a una de las dos, el contador deriva
- Los limitadores v3 y nativo tienen caminos distintos (Redis, memoria, Rust). Los tres deben respetarlo

### Cómo probarlo upstream

- `tests/unit/proxy/hooks/test_parallel_request_limiter.py`: con `holds_limiter_slot=False`, el contador de peticiones en curso no sube en pre-call, no baja en éxito ni en fallo y el contador por minuto no suma. Es el caso de `test_failure_event_skips_realtime_observer_without_decrementing_slots`, reescrito sin tipos del fork
- `tests/unit/proxy/hooks/test_parallel_request_limiter_v3.py` y `test_parallel_request_limiter_v3_native.py`: lo mismo para v3 en memoria y para el logger nativo
- Un test de `ProxyLogging.pre_call_hook` que compruebe que con el flag se ejecutan los demás callbacks (guardrails incluidos) y no los limitadores
- Un test que envíe `holds_limiter_slot` en el cuerpo y en `metadata` y compruebe que se ignora

## 2. Helper público de SSE de error y registro de mapeadores de excepciones

### Problema en términos upstream

Los clientes de la Responses API que piden `stream: true` esperan los errores como un evento `response.failed` dentro de un cuerpo SSE. Si el proveedor falla antes del primer chunk por saturación, el proxy hoy responde con un error JSON 503 (`OverloadedProxyException`), y algunos clientes de streaming no lo interpretan como un error recuperable

Un proveedor o una integración que quiera responder con un frame SSE propio tiene dos obstáculos:

1. Las cabeceras SSE estándar del proxy (`_sse_stream_headers`, con keepalive y desactivación de buffering) son privadas de `common_request_processing.py`, y `create_response` convierte un primer chunk de error en un error JSON. No hay forma pública de devolver un `StreamingResponse` con frames de error ya construidos y las cabeceras estándar
2. La traducción de excepciones del proveedor a `ProxyException` y a frames SSE tardíos está en ramas `isinstance` dentro de `handle_llm_api_exception` y `_responses_late_failure_frames`. Añadir un tipo de excepción exige editar el hub

### API o fix mínimo

1. `stream_error_frames(frames: Sequence[str], headers: Mapping[str, str] | None = None) -> StreamingResponse` en `litellm.proxy.common_request_processing`, que emite los frames tal cual con `media_type="text/event-stream"` y las mismas cabeceras que `create_response` usa para un stream normal
2. Un registro de mapeadores: `register_proxy_exception_mapper(exc_type: type[BaseException], mapper: ProxyExceptionMapper)`, donde el mapper recibe la excepción, la ruta y las cabeceras ya redactadas, y devuelve una `ProxyException` y opcionalmente los frames SSE para el caso de stream. `handle_llm_api_exception`, `_responses_late_failure_frames` y el `except` de `responses_api` consultan el registro antes de su lógica por defecto
3. Opcional: que el `except` de `responses_api` use `stream_error_frames` cuando el mapper aporta frames y la petición es de streaming

Sin mapeadores registrados el comportamiento es idéntico al actual

### Código del fork que borraría

| Fichero | Líneas del fork en el fichero | Líneas que se borran |
|---|---|---|
| `litellm/proxy/common_request_processing.py` | +40/-2 | unas +27 (clase `CodexCapacityProxyException` con `sse_frame` y `as_stream`, dos ramas `isinstance` en `_responses_late_failure_frames`, rama de `CodexCapacityError` en `handle_llm_api_exception`) |
| `litellm/proxy/response_api_endpoints/endpoints.py` | +38/-16 | unas +13/-6 (import y el `try/except CodexCapacityProxyException` que devuelve `as_stream()`) |

La lógica pasa a un mapper registrado desde la extensión junto a `llms/chatgpt/capacity_retry.py`. El resto de `endpoints.py` (liberación de plaza del WebSocket de Responses) es otra capacidad. En `common_request_processing.py` queda la rama que activa la cancelación por desconexión cuando `CodexCapacityRetry` está configurado (+6/-2); se podría cubrir con una segunda petición pequeña, que un proveedor pueda pedir cancelación por desconexión para `aresponses`

### Riesgos

- Orden y alcance del registro: un mapper demasiado amplio (`Exception`) podría capturar errores de otros proveedores. El registro debe resolver por tipo exacto o por MRO, del más específico al más general, y los tests deben cubrir que los tipos no registrados siguen el camino por defecto
- Formato de cable: el frame `response.failed` tiene que seguir siendo idéntico al actual (`type`, `code: server_is_overloaded`, `message`) y el código de estado del stream sigue siendo 200. Un test de golden del cuerpo SSE lo fija
- Las cabeceras de coste y de rate limit que hoy acompañan a los errores deben seguir presentes en el `StreamingResponse`

### Cómo probarlo upstream

- `tests/unit/proxy/test_common_request_processing.py`: un mapper registrado para una excepción de prueba produce la `ProxyException` esperada en `handle_llm_api_exception` y los frames esperados en `_responses_late_failure_frames`; sin mapper, el resultado es el actual
- Un test de endpoint de `/v1/responses` con `stream: true` y un proveedor simulado que lanza la excepción de prueba antes del primer chunk: respuesta 200, `content-type: text/event-stream`, cabeceras SSE estándar y un único frame `response.failed`
- Un test de `stream_error_frames` que compare sus cabeceras con las de un stream normal de `create_response`

## 3. Contribución de features a `LAZY_FEATURES` y de rutas a `openai_routes`

### Problema en términos upstream

Quien instala LiteLLM como dependencia y añade routers propios (integraciones, rutas compatibles con OpenAI adicionales) tiene dos puntos cerrados:

1. `LAZY_FEATURES` es una tupla `Final` construida en import. No se puede añadir una feature, ni ajustar la de otra (por ejemplo excluir un subprefijo de su matcher), sin editar `_lazy_features.py`. Además, `LazyFeature.matches` solo admite prefijo y sufijo, y algunas rutas necesitan un patrón (un segmento variable en medio de la ruta)
2. `LiteLLMRoutes.openai_routes` es un `Enum` con una lista literal. Una ruta LLM añadida por una integración no se reconoce como ruta OpenAI en las comprobaciones de acceso de claves sin editar `_types.py`

### API o fix mínimo

1. Un campo opcional `LazyFeature.matcher: Callable[[str], bool] | None = None`. Si está presente, `matches` lo usa en lugar de prefijo y sufijo
2. Un punto de contribución para el registro: `LAZY_FEATURES` se calcula aplicando, en orden, los contribuidores registrados en el grupo de entry points `litellm.proxy.lazy_features`. Cada contribuidor es `Callable[[tuple[LazyFeature, ...]], tuple[LazyFeature, ...]]` y puede insertar features relativas a otra por nombre o sustituir una feature por nombre con `dataclasses.replace`. Si un contribuidor nombra una feature que no existe, el import falla con un error claro, para que un renombrado upstream se vea en el primer test y no deje rutas sin montar en silencio
3. Para `openai_routes`, un grupo de entry points `litellm.proxy.openai_routes` cuyas funciones devuelven `tuple[str, ...]`, concatenado al final de la lista. Las comprobaciones de ruta solo prueban pertenencia, así que el orden no cambia decisiones de acceso

Sin entry points instalados, `LAZY_FEATURES` y `openai_routes` son exactamente los actuales

### Código del fork que borraría

| Fichero | Líneas del fork en el fichero | Líneas que se borran |
|---|---|---|
| `litellm/proxy/_lazy_features.py` | +12/-2 | +10/-1 (campo `matcher`, rama en `matches`, `_with_contributions`). Las otras +2/-1 son el `try/except/else` de `_install`, cosmético, con destino `hygiene` |
| `litellm/proxy/_types.py` | +10 | +2 (import de `contributed_openai_routes` y el splice en `openai_routes`) |
| `tests/unit/proxy/test__lazy_features.py` | +13/-5 | entero; el test de `/usage/ai/chat` pasa a `tests/extension` |

`staticduo_litellm/compatibility/routes.py` (132 líneas) se queda casi igual: `contribute_lazy_features` y `contributed_openai_routes` pasan a registrarse por entry point en `pyproject.toml` de la extensión. Con esta propuesta y la reversión cosmética, `_lazy_features.py` y su test vuelven a bytes de upstream. `_types.py` conserva parches con target `core` (`disallowed_tools` de MCP y dos campos de `SpendLogsMetadata`) y los 4 de la propuesta 1

### Riesgos

- Los contribuidores se ejecutan en import del proxy: un contribuidor lento o con efectos secundarios retrasa el arranque. Debe ser una función pura sobre la tupla
- Un contribuidor que estrecha una feature upstream puede dejar rutas upstream sin montar. El error por nombre inexistente cubre el renombrado, no el cambio de semántica; los tests de la integración deben cubrir sus propias rutas
- El snapshot OpenAPI de rutas perezosas (`_lazy_openapi_snapshot.json`) cambia si hay contribuciones; upstream lo genera sin entry points, así que su snapshot no se ve afectado

### Cómo probarlo upstream

- `tests/unit/proxy/test__lazy_features.py`: una feature con `matcher` casa por el matcher y no por prefijo; con un contribuidor de prueba registrado por monkeypatch del cargador de entry points, la feature insertada aparece antes o después del ancla, la feature sustituida conserva su nombre y un ancla inexistente falla en import
- Un test de rutas que registre una ruta de prueba en `litellm.proxy.openai_routes` y compruebe que `RouteChecks` la trata como ruta LLM para una clave con acceso a modelos, y que sin el entry point se rechaza como hoy
- Un test sin entry points que compare `LAZY_FEATURES` y `openai_routes` con los valores actuales

## 4. Fix de datos en `model_prices_and_context_window.json` para gpt-image-2.5

### Problema en términos upstream

Las cuatro filas de modelos de generación de imágenes `gpt-image-2.5-flare`, `gpt-image-2.5-flare-2026-09-08`, `gpt-image-2.5-sunburst` y `gpt-image-2.5-sunburst-2026-09-08` declaran `supports_pdf_input: true`, que estos modelos no admiten, y su `source` apunta a la página genérica de precios en lugar de la página de cada modelo. `upstream/main` 9dd5f047 sigue con esos valores, en `model_prices_and_context_window.json` y en `litellm/model_prices_and_context_window_backup.json`

### API o fix mínimo

En los dos ficheros JSON y para las cuatro filas:

| Fila | Cambio |
|---|---|
| `gpt-image-2.5-flare` y `gpt-image-2.5-flare-2026-09-08` | quitar `supports_pdf_input`; `source` pasa a `https://developers.openai.com/api/docs/models/gpt-image-2.5-flare` |
| `gpt-image-2.5-sunburst` y `gpt-image-2.5-sunburst-2026-09-08` | quitar `supports_pdf_input`; `source` pasa a `https://developers.openai.com/api/docs/models/gpt-image-2.5-sunburst` |

Son exactamente las 8 operaciones de `pricing/catalog-v1.json` distintas de la fila privada

### Código del fork que borraría

| Fichero | Líneas del fork en el fichero | Qué pasa |
|---|---|---|
| `litellm/litellm_core_utils/get_model_cost_map.py` | +30/-11 | vuelve a bytes de upstream: `_overlay_rows`, `_catalog_entry` y los cambios en `_rows_with_rules_set`, `_install`, `get_model_cost_map`, `load_model_cost_map_for_import` y `_finalize_model_cost_map` existen para aplicar el overlay |
| `tests/unit/litellm_core_utils/test_get_model_cost_map.py` | +96/-3 | los tests del overlay se borran o pasan a `tests/extension` |
| `staticduo_litellm/pricing/catalog.py` y `catalog-v1.json` | 50 líneas y 9 operaciones | el overlay desaparece; la fila privada `chatgpt/gpt-live-1-codex` se registra con `litellm.register_model`, que upstream vuelve a aplicar tras cada recarga del catálogo |

El cambio propio en `model_prices_and_context_window.json` (`supports_tool_search` en dos filas, +2) es otro parche y no se ve afectado

### Riesgos

- `register_model` no puede quitar campos, por eso el fix de datos tiene que llegar upstream antes de retirar el overlay
- Los lectores de `GetModelCostMap.loaded_model_cost_map()` no ven registros hechos con `register_model` (por ejemplo `litellm/utils.py:4974`, `router_rust/surface/model_info.py:176`, `proxy/public_endpoints/public_endpoints.py:541`). Antes de borrar los hooks hay que comprobar que ninguno necesita `chatgpt/gpt-live-1-codex`; si alguno lo necesita, la fila privada exige otra solución o una petición upstream para que esos lectores incluyan los registros
- Upstream puede volver a generar esas filas desde su fuente y reintroducir los valores; un test de datos en upstream lo evita

### Cómo probarlo upstream

- Upstream ya usa tests por proveedor que comparan filas del catálogo con el backup (`test_backup_price_map_matches_main` en `tests/unit/cost/chat/providers/test_databricks.py`, `test_azure_ai_catalog_entry_source_and_backup_match`). Un test igual para las cuatro filas comprueba que el catálogo y el backup coinciden, que no declaran `supports_pdf_input` y que `source` es la página del modelo
- `litellm.supports_pdf_input(model="gpt-image-2.5-flare")` devuelve `False`

## 5. Resolver de credenciales por deployment para el proveedor ChatGPT

### Problema en términos upstream

El `Authenticator` del proveedor `chatgpt` lee los tokens OAuth de un único directorio por proceso (`CHATGPT_TOKEN_DIR`). Un proxy con varios deployments de `chatgpt/*` que deben usar cuentas distintas no puede expresarlo en la configuración: todos comparten la misma sesión. Los proveedores con API key resuelven esto con `api_key` por deployment, pero aquí no hay equivalente

### API o fix mínimo

Un parámetro de deployment, por ejemplo `litellm_params.chatgpt_token_dir` o, más general, `litellm_params.credential_profile`, que el `Authenticator` use para elegir directorio de tokens y caché en memoria por perfil. Variante más abierta: un `Protocol` `ChatGPTCredentialResolver` registrable (`litellm.chatgpt_credential_resolver = ...`) que reciba los `litellm_params` del deployment y devuelva el directorio o el token. Sin el parámetro, el comportamiento es el actual

### Código del fork que borraría

| Fichero | Líneas del fork en el fichero | Qué pasa |
|---|---|---|
| `litellm/llms/chatgpt/authenticator.py` | +54/-419 | vuelve a bytes de upstream; hoy es una fachada sobre la extensión |

El motor de perfiles (`staticduo_litellm/providers/chatgpt/authenticator.py`, 438 líneas) seguiría en la extensión como resolver registrado, y el pin de hash de `authenticator.py` en `compatibility/release-manifest.json` dejaría de hacer falta

### Prioridad

Baja. Upstream no ha tocado `litellm/llms/chatgpt/authenticator.py` desde el 04/11 (0 commits desde `U` ni en los 30 días previos al 11/12): colisionó en 1 de 39 merges y dio 1 conflicto de 668. El ahorro es casi nulo mientras siga así. Conviene reabrir la propuesta cuando upstream vuelva a cambiar ese fichero, que es cuando la fachada empezaría a costar

### Riesgos

- Las cachés de token por perfil cambian el modelo de concurrencia del refresco OAuth; un refresco simultáneo de dos perfiles no debe compartir bloqueo ni fichero
- El resolver registrable expone credenciales a código de terceros cargado en el proceso; el parámetro de deployment es la opción más conservadora

### Cómo probarlo upstream

- Tests del `Authenticator` con dos directorios temporales: cada deployment lee y refresca su propio token, y sin parámetro se usa `CHATGPT_TOKEN_DIR`
- Un test de router con dos deployments `chatgpt/*` del mismo grupo y perfiles distintos que compruebe la cabecera de autorización enviada por cada uno

## 6. Entradas del ledger con target `upstream`

`fork-ledger.json` tiene 391 entradas con target `upstream` (de 716). La clasificación salió de reglas por ruta sobre el delta del 11/12 y el propio ledger pide refinarla capacidad a capacidad

### Por capacidad

Líneas: suma de añadidas y borradas de `git diff --numstat U HEAD`. Colisión y conflictos con la misma métrica que arriba, sumados por fichero

| Capacidad | Ficheros | De ellos tests | Líneas | Colisión acumulada | Conflictos de 668 | Conflictos de los 170 registrados |
|---|---|---|---|---|---|---|
| `provider_fixes` | 223 | 116 | 7.731 | 961 | 107 | 25 |
| `cost_accounting` | 75 | 35 | 3.314 | 327 | 56 | 15 |
| `router_rust` | 50 | 14 | 2.437 | 241 | 34 | 12 |
| `auth_management` | 38 | 21 | 3.175 | 378 | 61 | 11 |
| `hosted_vllm` | 5 | 2 | 576 | 15 | 9 | 4 |
| Total | 391 | 188 | 17.233 | 1.922 | 267 | 67 |

188 de las 391 entradas son tests upstream editados. No son fixes por sí mismos: o acompañan a un fix que se proponga, o expresan semántica del fork y deben pasar a tests propios (fase 2 de `ALTERNATIVAS.md`)

### Top 10 por líneas cambiadas, sin tests

| # | Fichero | Líneas | Colisión | Conflictos de 668 | Qué contiene | Veredicto |
|---|---|---|---|---|---|---|
| 1 | `litellm/proxy/auth/user_api_key_auth.py` | +150/-63 | 29 | 9 | `get_websocket_api_key`, que acepta en WebSocket las mismas cabeceras de clave que en HTTP (cabecera personalizada, `x-litellm-api-key`, `Authorization`, `api-key`, subprotocolo `openai-insecure-api-key.`); modelo realtime fijado que no se reescribe en fallback de presupuesto; crédito de rollover | mixto: la extracción de clave en WebSocket es un fix general; el modelo fijado es `realtime_live` y conviene reclasificarlo |
| 2 | `litellm/integrations/prometheus.py` | +120/-90 | 20 | 5 | tipado de la factoría de métricas y guardas `NoOpMetric`; la etiqueta de identidad del deployment en fallos cae a los metadatos de `litellm_params` | casi todo tipado: `hygiene`. La caída a metadatos es un fix general pequeño |
| 3 | `litellm/llms/custom_httpx/llm_http_handler.py` | +151/-43 | 21 | 2 | `finalize_request` y `transform_extra_body` del proveedor; cabecera de afinidad por defecto; stream nativo forzado y reintento de capacidad para `chatgpt` | mayoritariamente `chatgpt_codex`: reclasificar hacia los seams `exception_mapper` y `retry_classifier`. El gancho `finalize_request` puede ser general |
| 4 | `litellm/llms/vertex_ai/gemini/vertex_and_google_ai_studio_gemini.py` | +97/-93 | 9 | 0 | extracción de la transformación de tools a helpers para cumplir contratos de tipo | `hygiene`: devolver a bytes upstream salvo que un test muestre un cambio de comportamiento |
| 5 | `litellm/litellm_core_utils/prompt_templates/common_utils.py` | +154/-20 | 13 | 1 | `request_contains_provider_file_ids`, que detecta referencias a ficheros ligados a una cuenta del proveedor en varios dialectos; reescritura tipada del recorrido de imágenes | específico de multicuenta ChatGPT: reclasificar a `chatgpt_codex` |
| 6 | `litellm/proxy/management_endpoints/key_management_endpoints.py` | +107/-45 | 27 | 4 | `GenerateKeyHelperPayload` como `TypedDict`; 403 en lugar de error genérico al regenerar una clave sin licencia | el 403 es un fix general pequeño; el `TypedDict` es tipado y va a `hygiene` |
| 7 | `litellm/llms/hosted_vllm/chat/transformation.py` | +137/-3 | 8 | 5 | unir mensajes `system` y `developer` para plantillas de chat que solo admiten uno; validación del campo de razonamiento; normalización de `reasoning_effort` para modelos DeepSeek | general, buen candidato detrás de opción de configuración |
| 8 | `litellm/proxy/spend_tracking/spend_management_endpoints.py` | +99/-25 | 10 | 1 | validación y tope de paginación de `/spend/logs` legado; el filtro de `session_id` respeta el alcance del llamante en totales y ordenación | general, buen candidato; la parte de alcance tiene impacto de seguridad |
| 9 | `litellm/router_rust/core.py` | +93/-30 | 26 | 8 | política de pools de perfiles ChatGPT, clasificación de errores de capacidad, desactivar fallbacks en grupos OAuth gestionados | mayoritariamente específico: reclasificar a `chatgpt_codex` y al seam `retry_classifier` |
| 10 | `litellm/proxy/management_endpoints/team_endpoints.py` | +82/-34 | 25 | 1 | crear el equipo y sus membresías en la misma transacción, con bloqueos consultivos para creaciones concurrentes que comparten miembros nuevos | general, buen candidato: corrige una carrera |

Del top 10, cuatro tienen un fix general claro (7, 8, 10 y la extracción de clave de WebSocket de 1), dos son sobre todo tipado que debería volver a bytes upstream (2 y 4, más el `TypedDict` de 6) y tres son específicos del fork mal clasificados por ruta (3, 5 y 9). Antes de proponer nada de este grupo conviene reclasificar esas entradas en `fork-ledger.json`, porque la cifra de 1.922 colisiones sobrestima lo que el upstreaming puede ahorrar

Cada fix general se propone por separado y en pequeño: las 9 PRs anteriores de features grandes se cerraron sin merge. Una PR aceptada retira su entrada del ledger
