# Android Builder (native Kotlin + WebView APK)

Two task types share one pinned starter at `_shared/android_template/base/`:

| `task_type` | What gets built |
|---|---|
| `android_apk` | A native Kotlin/AndroidX app. You write the UI + logic; Gradle compiles it. |
| `web_to_apk` | An existing `web_builds/<source>.tar.gz` is built and wrapped in the WebView shell. **You are not involved** — `_shared/android_build.sh` does it. |

## Pinned toolchain — never bump

- Gradle **8.9** (`gradle/wrapper/gradle-wrapper.properties`)
- AGP **8.6.1**, Kotlin **1.9.25** (`build.gradle.kts`)
- `compileSdk 34`, `targetSdk 34`, `minSdk 24`, Java/Kotlin target **17**
- Namespace `com.artgen.app` (agent code lives there); `applicationId` is rewritten
  to `com.artgen.<slug>` by the build script — do not touch it yourself.
- AndroidX: `core-ktx 1.13.1`, `appcompat 1.7.0`, `material 1.12.0`,
  `webkit 1.11.0`, `constraintlayout 2.1.4`. JUnit 4.13.2 for unit tests.

Any version change will fight the runner's preinstalled Android SDK and make the
build slow or broken. Adding a dependency is allowed only when the brief truly
needs it, and it must resolve from `google()` / `mavenCentral()`.

## Hard rules

1. **Work only inside `/tmp/product_work/$PROJECT_NAME`.** The template has
   already been copied there. Never edit `_shared/android_template/base` during a
   build.
2. **Real, compiling code.** No `TODO()`, no placeholder screens, no unused
   imports. Kotlin must compile on the first `assembleDebug`.
3. **Material 3.** Theme is `Theme.Material3.DayNight.NoActionBar`. Use
   `MaterialButton`, `MaterialCardView`, `MaterialToolbar`, `TextInputLayout`,
   etc. Dark-friendly colours from `res/values/colors.xml`.
4. **Pure logic goes in plain Kotlin classes** (no Android imports) so
   `app/src/test/java/com/artgen/app/*Test.kt` can unit-test it with JUnit 4.
   At least one meaningful unit test per non-trivial behaviour.
5. **No emulator, no `connectedAndroidTest`.** The gate is
   `./gradlew --no-daemon testDebugUnitTest assembleDebug`.
6. **Do not delete** `SPEC.md`, `gradlew`, `gradle/wrapper/*`, `settings.gradle.kts`
   or the pinned versions in `build.gradle.kts`.
7. Keep `android:exported="true"` on the launcher activity, keep the
   `internet` permission only if the app needs network, and keep
   `hardwareAccelerated="true"` for the WebView shell.

## WebView shell facts (for `web_to_apk` and any hybrid screen)

- Content is served from `https://appassets.androidplatform.net/assets/www/…`
  through `WebViewAssetLoader`; `assets/` maps to `app/src/main/assets/`.
- `assets/www/index.html` **must** exist; the build fails without it.
- Relative asset URLs work. Absolute `/assets/…` URLs are rewritten to `./…`
  by the build script, but prefer relative paths in new code.
- ES modules, `fetch`, `localStorage` and WebGL work off this origin — there is
  no `file://` CORS problem. Keep `javaScriptEnabled`, `domStorageEnabled`,
  hardware layer type, and the back-button history handling intact.
- Never enable `allowFileAccess` / `allowContentAccess`; never add a
  `file://` fallback.

## Native (`android_apk`) structure that passes

```
app/src/main/java/com/artgen/app/
    MainActivity.kt        single-activity host, edge-to-edge + insets
    <Feature>ViewModel.kt  state as StateFlow / MutableStateFlow
    <Feature>Engine.kt     pure Kotlin (unit-tested, no Android imports)
app/src/main/res/
    layout/activity_main.xml
    layout/…                real views, ConstraintLayout / LinearLayout
    values/strings.xml      every user-visible string
    values/colors.xml       reuse artgen_bg / artgen_accent / artgen_text
app/src/test/java/com/artgen/app/
    <Feature>EngineTest.kt
```

Timer/state details that bite:

- Persist with `SavedStateHandle` or `onSaveInstanceState`; never store state in
  a companion object.
- For timers use a coroutine on `Dispatchers.Main` + `lifecycleScope`, cancel in
  `onStop`, and derive remaining time from an end timestamp — not a decrementing
  counter, which drifts when the app is backgrounded.
- Format durations with `String.format(Locale.US, ...)` or manual mm:ss math so
  unit tests are deterministic.

## Failure signatures and fixes

| Error | Cause | Fix |
|---|---|---|
| `Unresolved reference: R` | layout not saved / wrong package | layout is under `res/layout/`, package `com.artgen.app` |
| `Cannot access 'X': it is private` | logic in Activity, tested directly | move logic to the pure engine class |
| `Unsupported class file major version` | Java 21 used | runner must use JDK 17 (`actions/setup-java`, temurin 17) |
| `SDK location not found` | `ANDROID_HOME` missing | `android_build.sh` exports it; don't override |
| `Failed to find target with hash string 'android-34'` | platform missing | script installs `platforms;android-34` on demand |
| `Duplicate class kotlin-stdlib` | manual stdlib dependency | remove it; Kotlin plugin adds stdlib |

## Latest API docs (Context7 MCP)

The Architect and Builder stages run with a `context7` docs MCP available
(`@upstash/context7-mcp` through npx). Use it when a change depends on a
library version whose API you are not 100% sure of — Three.js loaders, Vite
config keys, Express middleware, AndroidX/Material releases.

- Ask for the exact package + version and read the signature before writing the
  call; never guess an option name.
- Do not paste docs into the app — write the code.
- If Context7 is rate-limited, slow or fails to start, continue with your own
  knowledge and the version pinned in the project. A docs server must never
  fail a build.
- QA and repair stages run without MCP on purpose, so verification never
  depends on an external service.

## Project memory (`CONTEXT.md`) and incremental upgrades

Every verified build writes `CONTEXT.md` into the project root (stack, key
files, entrypoints, `artgen.run.json`, last QA gate, changelog) and the source
archive keeps it. When the same project name is built again, the pipeline
restores the previous archive before Stage 1 and the Architect writes
`UPDATE_PLAN.md`.

- Read `CONTEXT.md` and `UPDATE_PLAN.md` first; they outrank your assumptions.
- Preserve the app name, title, design and working features.
- Touch only the files the plan lists; add new files for new features.
- Append to the changelog through the build; never rewrite its history.

## Definition of done

`STATUS` file says `VERIFIED`, `/tmp/$PROJECT_NAME.apk` exists, is > 500 KB, is a
valid zip, carries `AndroidManifest.xml`, and (for `web_to_apk`) contains
`assets/www/index.html`.
