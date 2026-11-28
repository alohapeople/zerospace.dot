# Audio local nativo de macOS

El helper arm64 convierte por bloques con AVFoundation a WAV mono 16 kHz/s16.
SpeechAnalyzer/SpeechTranscriber reconoce el idioma elegido en macOS 26+.
FFmpeg, MLX y el modelo Whisper se conservan como alternativas.

## Preparación y selección

La candidata actual del instalador incluye Audio y un selector alimentado por
`SpeechTranscriber.supportedLocales`. Preselecciona el idioma preferido del SO
sólo cuando Apple devuelve un equivalente soportado del mismo idioma. Una
selección guardada tiene prioridad. La sugerencia no se guarda ni descarga nada.
Si Apple Speech no está disponible, oculta los controles y conserva FFmpeg y
Whisper con detección automática de idioma.

«Download and use language» inicia una preparación explícita de hasta 15 minutos.
Muestra progreso en unidades de Apple (no se presentan como bytes), sin reintentos
automáticos. `AssetInventory.assetInstallationRequest` reserva el idioma; nunca
libera reservas de otros consumidores. Puede reutilizar recursos ya descargados.
Un proceso nuevo comprueba que el módulo está instalado bajo la identidad del
helper consumidor antes de guardar `config/audio.json` de forma atómica, 0600.
Un error conserva la selección anterior. La consulta y la transcripción no
instalan recursos. CLI: `zerospace audio status --json` y
`zerospace audio setup --locale es_ES --json` (usar un código devuelto por status).
Consulta bajo SH; preparación bajo EX; ambas conservan los controles nativos de
identidad, cierre, operación pendiente e integridad de instalación.

## Distribución y ejecución

El builder de la candidata compila con Xcode/SDK 26+ y firma ad hoc mediante
`sh packaging/macos/native/audio/build.sh /ruta/absoluta/zerospace-audio`, con
identificador `com.alohapeople.zerospace.audio`. El usuario ejecuta un binario
precompilado. El instalador piloto puede tener otros requisitos de CLT propios.

La release incluye `app/libexec/zerospace-audio` y `app/audio-adapter.json` con su
SHA-256. Ambos quedan dentro del inventario y hash existentes de app. Instalación
y actualización restauran el permiso de ejecución; conservan config/audio.json.
El zipapp copia exactamente el adaptador y su contrato, sin dependencias de MLX.
El ASR localiza la instalación desde su ruta canónica de modelo en ROOT/models,
lee la selección en cada petición y verifica el binario antes de ejecutarlo.
Instalaciones anteriores sin descriptor mantienen su comportamiento.

Verbos: capabilities LOCALE, decode SOURCE NEW_DESTINATION,
transcribe PCM_SOURCE LOCALE y prepare-assets LOCALE. JSON acotado por stdout;
progreso sólo en preparación. Sin micrófono, shell ni búsqueda por PATH.
Los hijos se registran en el contexto nativo, tienen plazo y se recogen antes de
fallback. Una limpieza no confirmada impide continuar. Una actualización puede
cambiar la identidad de los recursos: el consumidor vuelve a comprobarla y usa
Whisper si falta preparación; Audio permite prepararlos de nuevo.

Conversión y reconocimiento tienen fallback independiente cuando Apple está
disponible. Whisper recibe ndarray float32 por su API pública y evita una segunda
conversión FFmpeg. Sin idioma Apple guardado, Whisper detecta el idioma.

## Comprobación y alcance

Regresiones en tests/test_native_audio.py y, en la candidata,
tests/installer/test_audio_setup.py, test_native_gui.py y test_release_builder.py.
Incluyen consulta sin efectos, idioma no soportado, fallo de descarga, verificación
posterior, selección anterior, integridad, timeout, cierre, empaquetado y procesos
reales del instalador en raíces aisladas.

No se retiran dependencias ni se activa producción. La distribución condicional
de FFmpeg/MLX/modelo requiere un bloque independiente. La comprobación real con
recursos ya presentes no demuestra una descarga completa en un Mac vacío.
