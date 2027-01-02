// app/build.gradle.kts
// MedicalFactChecker Android App - Module Build Configuration

import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.serialization")
    id("com.google.dagger.hilt.android")
    id("com.google.devtools.ksp")
    id("kotlin-parcelize")
    id("org.jetbrains.kotlin.plugin.compose")
}

// The APK's ABIs must be exactly the ones bmlib's AAR carries its Rust library
// for, and the AAR's minimum SDK is 26 too. 64-bit only (maintainer decision
// 2026-10-17, doc/cross_platform/bmlib_sync/uniffi_spike.md).
val bmlibAbis = listOf("arm64-v8a", "x86_64")
val appMinSdk = 26

android {
    namespace = "com.bmlibrarian.factchecker"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.bmlibrarian.factchecker"
        minSdk = appMinSdk
        targetSdk = 36
        versionCode = 4
        versionName = "1.9.0"

        // Custom test runner for Hilt dependency injection in instrumented tests
        testInstrumentationRunner = "com.bmlibrarian.factchecker.HiltTestRunner"

        // 64-bit only: the ABIs bmlib's AAR carries its Rust library for. JNA
        // brings 32-bit libraries too, so without the filter a 32-bit device
        // would install the app and crash at its first call.
        ndk {
            abiFilters += bmlibAbis
        }

        vectorDrawables {
            useSupportLibrary = true
        }

        // Room schema export for migrations
        ksp {
            arg("room.schemaLocation", "$projectDir/schemas")
        }
    }

    // Play upload key: read from keystore.properties (gitignored) when present;
    // without it the release build stays unsigned so CI and other checkouts build.
    val keystoreFile = rootProject.file("keystore.properties")
    if (keystoreFile.exists()) {
        val keystoreProps = Properties().apply { keystoreFile.inputStream().use { load(it) } }
        fun prop(key: String): String =
            keystoreProps.getProperty(key) ?: error("keystore.properties has no $key")
        signingConfigs {
            create("release") {
                storeFile = rootProject.file(prop("storeFile"))
                storePassword = prop("storePassword")
                keyAlias = prop("keyAlias")
                keyPassword = prop("keyPassword")
            }
        }
    } else {
        logger.warn("keystore.properties not found: the release build is UNSIGNED")
    }

    buildTypes {
        debug {
            isDebuggable = true
            applicationIdSuffix = ".debug"
        }
        release {
            signingConfigs.findByName("release")?.let { signingConfig = it }
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }
}

// The transparency parity guard (#105) reads its fixtures from the shared
// cross-platform contract at the repository root, outside every Gradle source
// set. Declaring that directory as a test input is what makes an edit to the
// contract alone invalidate the test task: without it Gradle sees no changed
// input, reports UP-TO-DATE, and the Android half of the drift guard silently
// does not run — precisely the incomplete-edit case the guard exists to catch.
val transparencyParityFixtures: File =
    rootProject.file("../../doc/cross_platform/transparency_parity")

// The answered-lookup verb contract (#447), read the same way and for the same
// reason: an edit to the contract alone must re-run the Android half.
val requestFailureParityFixtures: File =
    rootProject.file("../../doc/cross_platform/request_failure_parity")

// The Unpaywall landing-page contract (#464), read the same way and for the same
// reason: an edit to the contract alone must re-run the Android half.
val fulltextParityFixtures: File =
    rootProject.file("../../doc/cross_platform/fulltext_parity")

// The relevance-score contract, read the same way and for the same reason.
val llmParityFixtures: File =
    rootProject.file("../../doc/cross_platform/llm_parity")

tasks.withType<Test>().configureEach {
    // Absent in a partial checkout of android/ alone; the test itself fails with
    // a clear message in that case, so do not break configuration over it.
    if (transparencyParityFixtures.isDirectory) {
        inputs.dir(transparencyParityFixtures)
            .withPathSensitivity(PathSensitivity.RELATIVE)
            .withPropertyName("transparencyParityFixtures")
    }
    if (requestFailureParityFixtures.isDirectory) {
        inputs.dir(requestFailureParityFixtures)
            .withPathSensitivity(PathSensitivity.RELATIVE)
            .withPropertyName("requestFailureParityFixtures")
    }
    if (fulltextParityFixtures.isDirectory) {
        inputs.dir(fulltextParityFixtures)
            .withPathSensitivity(PathSensitivity.RELATIVE)
            .withPropertyName("fulltextParityFixtures")
    }
    if (llmParityFixtures.isDirectory) {
        inputs.dir(llmParityFixtures)
            .withPathSensitivity(PathSensitivity.RELATIVE)
            .withPropertyName("llmParityFixtures")
    }
}

// bmlib's Rust crate through UniFFI, as bmlib's own Android library
// (doc/cross_platform/bmlib_sync/uniffi_spike.md). The committed AAR
// (bmlibAndroidAar, from the bmlib release; BmlibFFI.pin.json holds its digest)
// carries the Kotlin bindings, the .so for both ABIs and the R8 keep rules, so
// an APK or bundle needs no Rust and never ships without the library.
//
// JVM unit tests cannot load an Android .so. They load a host libbmlib_ffi
// through JNA, which cargo builds from a bmlib checkout named by `bmlib.dir` in
// local.properties (relative to this project's root, where local.properties
// lives) or BMLIB_DIR in the environment (CI: an actions/checkout of
// hherb/bmlib at the pinned commit).
//
// - The checkout must be at the commit the AAR was built from:
//   BmlibFFI.pin.json's bmlibCommit, the one pin both apps share. checkBmlibPin
//   refuses any other commit, or uncommitted changes under rust/, before cargo
//   runs, because a library from another commit may fail UniFFI's checksum
//   check at its first call, or pass it and misread a record (the checksums
//   cover function signatures, not a record's fields).
//   -Pbmlib.allowUnpinnedCommit=true builds anyway, with a warning.
// - With no checkout configured, nothing below runs and the bmlib FFI tests
//   skip themselves (CI fails if they skip).
val bmlibAndroidAar = "libs/bmlib-android-0.7.0.aar"
val bmlibDir: File? = run {
    val props = Properties()
    val local = rootProject.file("local.properties")
    if (local.isFile) local.inputStream().use { props.load(it) }
    (props.getProperty("bmlib.dir") ?: System.getenv("BMLIB_DIR"))
        ?.takeIf { it.isNotBlank() }
        ?.let { rootProject.file(it) }
}
val bmlibHostLib = layout.buildDirectory.dir("generated/bmlib/host")
val bmlibPinFile: File = rootProject.file("../../Packages/BioMedLit/Frameworks/BmlibFFI.pin.json")
val bmlibAllowUnpinnedProperty = "bmlib.allowUnpinnedCommit"
val bmlibAllowUnpinned: Boolean =
    (findProperty(bmlibAllowUnpinnedProperty) as String?)?.toBoolean() == true
val bmlibLibraryName = "libbmlib_ffi.so"

/** The pin's `bmlibCommit` (a full 40-hex SHA), or null when the pin has none. */
fun bmlibPinnedCommit(pin: File): String? {
    if (!pin.isFile) return null
    return Regex("\"bmlibCommit\"\\s*:\\s*\"([0-9a-f]{40})\"")
        .find(pin.readText())
        ?.groupValues
        ?.get(1)
}

/** The trimmed output of `git -C <dir> <args>`, or null when git fails. */
fun gitOutput(dir: File, vararg args: String): String? {
    val process = ProcessBuilder(listOf("git", "-C", dir.absolutePath) + args)
        .redirectErrorStream(true)
        .start()
    val output = process.inputStream.bufferedReader().readText().trim()
    return if (process.waitFor() == 0) output else null
}

if (bmlibDir != null) {
    val rustWorkspace = File(bmlibDir, "rust")
    val rustInputs = fileTree(rustWorkspace) {
        include("bmlib/src/**", "bmlib-ffi/src/**", "**/Cargo.toml", "Cargo.lock", "bmlib-ffi/uniffi.toml")
    }
    // Where the host build lands: CARGO_TARGET_DIR when set (relative to the
    // Rust workspace, where cargo runs), else rust/target. It is passed to
    // cargo as --target-dir too, so a .cargo/config.toml target-dir cannot
    // send cargo and the copy below to different places.
    val cargoTargetDir: File = System.getenv("CARGO_TARGET_DIR")
        ?.takeIf { it.isNotBlank() }
        ?.let { File(it).let { dir -> if (dir.isAbsolute) dir else File(rustWorkspace, it) } }
        ?: File(rustWorkspace, "target")

    val checkBmlibPin = tasks.register("checkBmlibPin") {
        group = "bmlib"
        description = "Refuse a bmlib checkout at another commit than BmlibFFI.pin.json's"
        val checkout = bmlibDir
        val pin = bmlibPinFile
        val allowUnpinned = bmlibAllowUnpinned
        doLast {
            val pinned = bmlibPinnedCommit(pin)
            val head = gitOutput(checkout, "rev-parse", "HEAD")
            val changes = gitOutput(checkout, "status", "--porcelain", "--", "rust")
            val problem = when {
                pinned == null -> "no bmlibCommit could be read from $pin"
                head == null -> "$checkout is not a git checkout, so its commit cannot be checked"
                head != pinned -> "$checkout is at $head, but the committed AAR was built " +
                    "from $pinned (BmlibFFI.pin.json)"
                changes == null -> "git status failed in $checkout, so uncommitted changes under rust/ " +
                    "cannot be ruled out"
                changes.isNotEmpty() -> "$checkout has uncommitted changes under rust/:\n$changes"
                else -> null
            }
            if (problem != null) {
                if (!allowUnpinned) {
                    throw GradleException(
                        "bmlib's host library would not match the AAR's bindings: $problem. " +
                            "Check out the pinned commit, or pass -P$bmlibAllowUnpinnedProperty=true " +
                            "to build it anyway (a mismatch may fail UniFFI's checksum check, or pass it and misread a record)."
                    )
                }
                logger.warn(
                    "WARNING: -P$bmlibAllowUnpinnedProperty=true: building bmlib's host library " +
                        "UNPINNED, so it may not match the AAR's bindings: $problem"
                )
            }
        }
    }

    // The host build JVM unit tests load through JNA.
    val cargoHostBmlib = tasks.register<Exec>("cargoHostBmlib") {
        group = "bmlib"
        description = "Build the host libbmlib_ffi for JVM unit tests"
        dependsOn(checkBmlibPin)
        workingDir = rustWorkspace
        inputs.files(rustInputs)
        outputs.dir(bmlibHostLib)
        commandLine(
            "cargo", "build", "-p", "bmlib-ffi", "--profile", "release-ffi",
            "--target-dir", cargoTargetDir.absolutePath
        )
        doLast {
            val built = File(cargoTargetDir, "release-ffi")
            // A dylib overwritten in place keeps its old code-signature cache entry on
            // macOS, and the next test JVM that loads it is killed (exit 137) after a re-pin,
            // so the host directory is emptied before every copy.
            delete(bmlibHostLib)
            copy {
                from(built) {
                    include("libbmlib_ffi.dylib", bmlibLibraryName, "bmlib_ffi.dll")
                }
                into(bmlibHostLib)
            }
            if (bmlibHostLib.get().asFile.listFiles().isNullOrEmpty()) {
                throw GradleException("cargo built no host libbmlib_ffi under $built")
            }
        }
    }

    tasks.withType<Test>().configureEach {
        dependsOn(cargoHostBmlib)
        systemProperty("jna.library.path", bmlibHostLib.get().asFile.absolutePath)
    }
}

dependencies {
    // Core Android
    implementation("androidx.core:core-ktx:1.12.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.7.0")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.7.0")
    implementation("androidx.activity:activity-compose:1.8.2")

    // Compose BOM - manages all Compose versions
    implementation(platform("androidx.compose:compose-bom:2024.02.00"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-graphics")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-extended")

    // Navigation
    implementation("androidx.navigation:navigation-compose:2.7.7")

    // Room Database
    implementation("androidx.room:room-runtime:2.6.1")
    implementation("androidx.room:room-ktx:2.6.1")
    ksp("androidx.room:room-compiler:2.6.1")

    // Retrofit + OkHttp for networking
    implementation("com.squareup.retrofit2:retrofit:2.9.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.squareup.okhttp3:logging-interceptor:4.12.0")

    // Kotlin Serialization (preferred over Gson for Kotlin)
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.6.2")
    implementation("com.jakewharton.retrofit:retrofit2-kotlinx-serialization-converter:1.0.0")

    // Retrofit Scalars converter for raw string responses (XML from PubMed)
    implementation("com.squareup.retrofit2:converter-scalars:2.9.0")

    // Coroutines
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.0")

    // Hilt Dependency Injection
    implementation("com.google.dagger:hilt-android:2.50")
    ksp("com.google.dagger:hilt-compiler:2.50")
    implementation("androidx.hilt:hilt-navigation-compose:1.2.0")

    // Security - Encrypted SharedPreferences
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    // MediaPipe - Text Embedding for semantic similarity scoring
    // Uses Universal Sentence Encoder for on-device embeddings
    implementation("com.google.mediapipe:tasks-text:0.10.14")

    // Markdown rendering
    implementation("io.noties.markwon:core:4.6.2")
    implementation("io.noties.markwon:ext-tables:4.6.2")
    implementation("io.noties.markwon:html:4.6.2")

    // PDF generation (AGPL license - compatible with open source projects)
    implementation("com.itextpdf:itext7-core:7.2.5")

    // Note: XML parsing uses built-in Android XmlPullParser - no external dependency needed
    // This is more efficient for large PubMed XML documents

    // TensorFlow Lite for on-device embeddings
    implementation("org.tensorflow:tensorflow-lite:2.14.0")
    implementation("org.tensorflow:tensorflow-lite-support:0.4.4")
    // Optional: NNAPI delegate for hardware acceleration on supported devices
    implementation("org.tensorflow:tensorflow-lite-gpu-delegate-plugin:0.4.4")

    // bmlib for Android (org.bmlib:bmlib-android): the bare AAR from the bmlib
    // release, until the library is on Maven Central. A bare file brings no
    // dependencies, so JNA, which its bindings call Rust through, is named here.
    implementation(files(bmlibAndroidAar))
    // JNA's AAR carries its dispatch library for each Android ABI; JVM unit
    // tests need the JAR, which carries the desktop ones (darwin-aarch64 etc.).
    // 5.19.1, not 5.14.0: 5.14.0's x86_64 libjnidispatch.so has 4 KB-aligned
    // LOAD segments; 5.19.1's are 16 KB-aligned on both shipped ABIs, as
    // Android 15+ devices with 16 KB pages require.
    implementation("net.java.dev.jna:jna:5.19.1@aar")
    testImplementation("net.java.dev.jna:jna:5.19.1")

    // Testing
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.8.0")
    testImplementation("io.mockk:mockk:1.13.9")
    testImplementation("app.cash.turbine:turbine:1.0.0")
    // Local HTTP server for tests that check what reaches the wire (#243);
    // keep in step with the okhttp version above
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    // A real XmlPullParser for JVM tests of the JATS parser: android.jar's
    // org.xmlpull classes are stubs that throw "not mocked" (#398)
    testImplementation("net.sf.kxml:kxml2:2.3.0")

    androidTestImplementation("androidx.test.ext:junit:1.1.5")
    androidTestImplementation("androidx.test.espresso:espresso-core:3.5.1")
    androidTestImplementation(platform("androidx.compose:compose-bom:2024.02.00"))
    androidTestImplementation("androidx.compose.ui:ui-test-junit4")

    // Hilt testing
    androidTestImplementation("com.google.dagger:hilt-android-testing:2.50")
    kspAndroidTest("com.google.dagger:hilt-compiler:2.50")

    debugImplementation("androidx.compose.ui:ui-tooling")
    debugImplementation("androidx.compose.ui:ui-test-manifest")
}
