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
| 6 | Entradas del ledger con target `upstream` | 362 ficheros | 1.633 | 198 | depende de cada fix | variable |

La 6 no es una propuesta sino un inventario. Su exposición agregada supera a las otras cinco juntas, pero no se ahorra de una vez: cada fichero necesita su propia PR, y 207 de esas entradas son tests. La sección 6 recoge la reclasificación del 11/12, que sacó 29 entradas de este grupo porque sus parches no eran fixes generales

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

`fork-ledger.json` tiene 362 entradas con target `upstream` (de 716). La primera clasificación salió de reglas por ruta sobre el delta del 11/12. El 11/12 se revisó el diff del fork de las 46 entradas con target `upstream` que no son tests y cambian más de 30 líneas: 29 se reclasificaron según lo que hace el parche y 17 siguen como `upstream`. Las 138 entradas que no son tests y cambian 30 líneas o menos (1.321 líneas en total) conservan la clasificación por ruta

### Reclasificación

| Target | Antes | Después |
|---|---|---|
| `core` | 236 | 257 |
| `extension` | 23 | 23 |
| `hygiene` | 51 | 57 |
| `seam` | 15 | 17 |
| `upstream` | 391 | 362 |

Criterio: el comportamiento propio de un proveedor o de una capacidad del fork pasa a `core` con su capacidad real, o a `seam` si encaja en un seam ya definido. Las ediciones solo de tipado, supresiones, refactor sin cambio de comportamiento o fin de línea pasan a `hygiene`. Solo los fixes generales siguen como `upstream`. Si un fichero mezcla un fix general con comportamiento propio dominante, manda lo propio, porque el fichero seguirá parcheado aunque upstream acepte el fix; la parte general se anota en la tabla

| Fichero | Líneas | Colisión | Conflictos de 668 | Capacidad anterior | Ahora | Motivo |
|---|---|---|---|---|---|---|
| `litellm/proxy/auth/user_api_key_auth.py` | +150/-63 | 29 | 9 | `auth_management` | `realtime_live`, core | autenticación WebSocket de llamadas realtime con modelo fijado y `call_id`; la extracción de clave en WebSocket (`get_websocket_api_key`) es la parte general |
| `litellm/integrations/prometheus.py` | +120/-90 | 20 | 5 | `cost_accounting` | `cosmetic`, hygiene | tipado de la factoría de métricas, guardas `NoOpMetric` y extracción a métodos de cierres upstream. Antes de revertir, comprobar que la factoría upstream pasa `buckets` y `multiprocess_mode` |
| `litellm/llms/custom_httpx/llm_http_handler.py` | +151/-43 | 21 | 2 | `provider_fixes` | `chatgpt_codex`, core | stream nativo forzado y reintento de capacidad para `chatgpt`, identidad OAuth en señalización realtime |
| `litellm/llms/vertex_ai/gemini/vertex_and_google_ai_studio_gemini.py` | +97/-93 | 9 | 0 | `provider_fixes` | `cosmetic`, hygiene | extracción a helpers para contratos de tipo, sin cambio de comportamiento declarado |
| `litellm/litellm_core_utils/prompt_templates/common_utils.py` | +154/-20 | 13 | 1 | `provider_fixes` | `chatgpt_codex`, core | detección de ficheros ligados a una cuenta del proveedor para el aislamiento multicuenta |
| `litellm/llms/hosted_vllm/chat/transformation.py` | +137/-3 | 8 | 5 | `hosted_vllm` | `hosted_vllm`, core | reenvío del razonamiento histórico y política de razonamiento, que dependen de módulos propios (`reasoning_content_utils.py`, `hosted_vllm/reasoning_policy.py`); unir mensajes `system` y `developer` es la parte general |
| `litellm/router_rust/core.py` | +93/-30 | 26 | 8 | `router_rust` | `chatgpt_codex`, core | política de pools de perfiles ChatGPT, clasificación de capacidad y grupos OAuth de Anthropic gestionados |
| `litellm/proxy/hooks/parallel_request_limiter_v3.py` | +109/-2 | 20 | 2 | `cost_accounting` | `realtime_live`, core | arrendamiento y renovación de la plaza de una llamada realtime (`RealtimeCallLease`) |
| `litellm/proxy/hooks/parallel_request_limiter.py` | +96/-7 | 6 | 4 | `cost_accounting` | `realtime_live`, core | reservas de adjuntos realtime; las 8 líneas de `InternalRequestOrigin` son la propuesta 1 |
| `litellm/router_rust/invoke/shaping.py` | +86/-6 | 11 | 3 | `router_rust` | `chatgpt_codex`, core | aplicación de la política de perfiles y exclusión de credenciales del llamante en deployments OAuth gestionados |
| `litellm/router_utils/fallback_event_handlers.py` | +92/-0 | 10 | 7 | `router_rust` | `chatgpt_codex`, core | pools de cuentas con replay de historial y validación de perfiles OAuth de Anthropic |
| `litellm/proxy-extras/litellm_proxy_extras/destructive_migrations/20261210013000_restore_daily_team_spend_key.sql` | +0/-87 | 0 | 0 | `cost_accounting` | `schema`, core | el fork no aplica la migración destructiva upstream de la clave de `LiteLLM_DailyTeamSpend` (tablas retenidas) |
| `litellm/litellm_core_utils/prompt_templates/file_id_utils.py` | +34/-44 | 5 | 2 | `provider_fixes` | `cosmetic`, hygiene | tipos `Sequence` y `Mapping` y transformación inmutable equivalente |
| `litellm/proxy/spend_tracking/ptu_flat_cost_rollup.py` | +32/-44 | 0 | 1 | `cost_accounting` | `schema`, core | retira la rama upstream de clave ancha que acompaña a esa migración |
| `litellm/proxy/management_endpoints/ui_sso.py` | +45/-22 | 8 | 3 | `auth_management` | `auth_management`, core | login con UI en otro host mediante `get_ui_base_url`, que solo existe en el fork |
| `litellm/proxy/response_api_endpoints/endpoints.py` | +38/-16 | 14 | 2 | `provider_fixes` | `responses_sse`, seam `exception_mapper` | el `except CodexCapacityProxyException` que devuelve SSE; es la propuesta 2 |
| `litellm/llms/openai/chat/gpt_transformation.py` | +47/-5 | 13 | 2 | `provider_fixes` | `hosted_vllm`, core | normalización del campo de razonamiento histórico, que es la misma capacidad propia; las sobrecargas son tipado |
| `litellm/ui/litellm-dashboard/public/assets/moyai/logos/deepseek.svg` | +25/-25 | 0 | 0 | `hosted_vllm` | `cosmetic`, hygiene | solo fin de línea |
| `litellm/messages/dispatch.py` | +44/-2 | 8 | 1 | `provider_fixes` | `anthropic`, core | cliente nativo de Anthropic e historial de thinking firmado y vacío |
| `litellm/scripts/build_core_distribution.py` | +38/-6 | 2 | 0 | `provider_fixes` | `build_ci`, core | incluye la extensión en la distribución del core |
| `litellm/proxy/common_utils/encrypt_decrypt_utils.py` | +19/-24 | 8 | 1 | `provider_fixes` | `cosmetic`, hygiene | quita un `try/except` que relanza y comentarios, sin cambio de comportamiento |
| `litellm/scripts/pre_commit_lint.sh` | +31/-10 | 2 | 0 | `provider_fixes` | `build_ci`, core | tooling de lint del fork (rechazo de `GIT_INDEX_FILE` alternativo, binarios locales del dashboard) |
| `litellm/router_rust/invoke/endpoints.py` | +36/-4 | 20 | 1 | `router_rust` | `chatgpt_codex`, core | recursos ligados a cuenta en fallbacks y experimentos silenciosos con OAuth de Anthropic; el 404 de tool de búsqueda desconocida es la parte general |
| `litellm/accounting/worker.py` | +10/-27 | 0 | 0 | `cost_accounting` | `schema`, core | retira la recomprobación de clave de la misma migración |
| `litellm/caching/caching_handler.py` | +30/-7 | 12 | 4 | `provider_fixes` | `anthropic`, core | no cachear llamadas por el SDK nativo de Anthropic |
| `litellm/proxy/spend_tracking/budget_reservation.py` | +28/-9 | 13 | 3 | `cost_accounting` | `anthropic`, core | reservas de presupuesto de suscripción con OAuth de Anthropic gestionado; el modelo ausente (`65f8037723`) es la parte general |
| `litellm/proxy/db/destructive_migrations.py` | +3/-31 | 1 | 0 | `provider_fixes` | `schema`, core | retira la detección de clave ancha de la misma migración |
| `litellm/rust/crates/python-bridge/src/logger/process.rs` | +4/-28 | 0 | 2 | `router_rust` | `router_rust`, hygiene | solo `mod tests`: el fork conserva una versión anterior del test upstream |
| `litellm/router_rust/invoke/streaming.py` | +30/-1 | 10 | 1 | `router_rust` | `router_rust`, seam `retry_classifier` | desenvuelve el error de capacidad en streams para el reintento; `response.reasoning_part.added` es la parte general |

Las 29 entradas suman 2.528 líneas, 289 colisiones y 69 conflictos de 668 que la cifra anterior atribuía al upstreaming. Las nuevas entradas `hygiene` (6 ficheros, 603 líneas) pueden volver a bytes upstream con el gate atribuido sin esperar a BerriAI

### Por capacidad

Líneas: suma de añadidas y borradas de `git diff --numstat U HEAD`. Colisión y conflictos con la misma métrica que arriba, sumados por fichero. Tests: rutas bajo `tests/`, ficheros `test_*.py`, tests de UI y tests de crates Rust

| Capacidad | Ficheros | De ellos tests | Líneas | Colisión acumulada | Conflictos de 668 | Conflictos de los 170 registrados |
|---|---|---|---|---|---|---|
| `provider_fixes` | 211 | 118 | 6.744 | 853 | 92 | 23 |
| `cost_accounting` | 68 | 43 | 2.653 | 268 | 41 | 13 |
| `router_rust` | 44 | 23 | 2.027 | 164 | 12 | 3 |
| `auth_management` | 36 | 21 | 2.895 | 341 | 49 | 9 |
| `hosted_vllm` | 3 | 2 | 386 | 7 | 4 | 2 |
| Total | 362 | 207 | 14.705 | 1.633 | 198 | 50 |

207 de las 362 entradas son tests upstream editados. No son fixes por sí mismos: o acompañan a un fix que se proponga, o expresan semántica del fork y deben pasar a tests propios (fase 2 de `ALTERNATIVAS.md`). Su clasificación sigue siendo la de las reglas por ruta

### Top 10 por líneas cambiadas, sin tests

| # | Fichero | Líneas | Colisión | Conflictos de 668 | Qué contiene | Veredicto |
|---|---|---|---|---|---|---|
| 1 | `litellm/proxy/management_endpoints/key_management_endpoints.py` | +107/-45 | 27 | 4 | 403 en lugar de error genérico al regenerar una clave sin licencia; `GenerateKeyHelperPayload` como `TypedDict` | el 403 es un fix general pequeño; el `TypedDict` es tipado y se revierte al proponerlo |
| 2 | `litellm/proxy/spend_tracking/spend_management_endpoints.py` | +99/-25 | 10 | 1 | validación y tope de paginación de `/spend/logs` legado; el filtro de `session_id` respeta el alcance del llamante en totales y ordenación | general, buen candidato; la parte de alcance tiene impacto de seguridad |
| 3 | `litellm/proxy/management_endpoints/team_endpoints.py` | +82/-34 | 25 | 1 | crear el equipo y sus membresías en la misma transacción, con bloqueos consultivos para creaciones concurrentes que comparten miembros nuevos | general, buen candidato: corrige una carrera |
| 4 | `litellm/proxy/auth/auth_checks.py` | +82/-20 | 27 | 8 | lecturas de membresía de equipo que fallan cerradas, `strict_grant_lookup` para rutas de enforcement, patrón de modelos permitido escapado como glob, objetos de usuario como mapping | general, con impacto de seguridad; proponer por separado el escape del patrón y la membresía fail-closed |
| 5 | `litellm/caching/redis_cache.py` | +66/-34 | 8 | 2 | transacciones con `WATCH` en Redis Cluster sobre el primario de la clave y reintento tras `MOVED`; fallback del pipeline en cluster (`c8c456fee0`) | general, pero revisar hunk por hunk: parte del diff es código upstream (`SET ... GET` con fallback para Redis anterior a 6.2) que el fork no tiene |
| 6 | `litellm/cost/shared/model_resolution.py` | +43/-17 | 1 | 0 | precio de perfiles de inferencia de Bedrock con las tarifas registradas del modelo servido; precio por deployment desde `model_info` registrado en los metadatos | general |
| 7 | `litellm/cost/shared/utils.py` | +33/-27 | 2 | 1 | detalle de tokens de imagen en caché con validación de que no superan los de entrada; quita un `cast` | general; el `cast` es tipado |
| 8 | `litellm/rust/crates/gateway/src/admit/checks/config.rs` | +27/-33 | 6 | 1 | el gateway exige redactar cabeceras MCP antes de registrar en S3 siempre que haya base de datos, porque el catálogo MCP es mutable | general, de seguridad |
| 9 | `litellm/proxy/policy_engine/policy_registry.py` | +24/-32 | 0 | 0 | las versiones de política recién publicadas se resuelven por ID y se descartan las antiguas | general |
| 10 | `litellm/google_genai/adapters/handler.py` | +41/-9 | 1 | 1 | conserva el uso facturado cuando falla la traducción a GenerateContent y registra un único resultado por petición adaptada | general |

Del top 10 anterior solo tres ficheros siguen como `upstream` (gestión de claves, spend y equipos); cinco eran comportamiento propio del fork y dos eran tipado. Ahora todo el top 10 tiene un fix general identificable. Aun así cada uno se propone por separado y en pequeño: las 9 PRs anteriores de features grandes se cerraron sin merge. Una PR aceptada retira su entrada del ledger
