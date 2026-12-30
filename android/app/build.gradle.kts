import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
}

// Release signing: keystore.properties next to this project (never committed), or LANSHARE_* env vars.
// keys: storeFile, storePassword, keyAlias, keyPassword
val signing = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
    System.getenv("LANSHARE_STORE_FILE")?.let { setProperty("storeFile", it) }
    System.getenv("LANSHARE_STORE_PASSWORD")?.let { setProperty("storePassword", it) }
    System.getenv("LANSHARE_KEY_ALIAS")?.let { setProperty("keyAlias", it) }
    System.getenv("LANSHARE_KEY_PASSWORD")?.let { setProperty("keyPassword", it) }
}
val hasSigning = listOf("storeFile", "storePassword", "keyAlias", "keyPassword").all { !signing.getProperty(it).isNullOrBlank() }

// Where the phone looks for updates. Override for testing: ./gradlew assembleRelease -PupdateBaseUrl=http://10.0.2.2:8000/
val updateBaseUrl = (findProperty("updateBaseUrl") as String?)
    ?: "https://raw.githubusercontent.com/iliassou45/lanshare/main/"

android {
    namespace = "com.example.wifisharinglaptop"
    compileSdk {
        version = release(37)
    }

    defaultConfig {
        applicationId = "io.github.iliassou45.lanshare"
        minSdk = 30
        targetSdk = 37
        versionCode = 11000
        versionName = "1.10.0"
        buildConfigField("String", "UPDATE_BASE_URL", "\"$updateBaseUrl\"")

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    signingConfigs {
        if (hasSigning) {
            create("release") {
                storeFile = file(signing.getProperty("storeFile"))
                storePassword = signing.getProperty("storePassword")
                keyAlias = signing.getProperty("keyAlias")
                keyPassword = signing.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            optimization {
                // Whole app: shrinking only some packages (packageScope) made the release crash on start.
                enable = true
            }
            if (hasSigning) signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
}

dependencies {
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.compose.material3)
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.graphics)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    testImplementation(libs.junit)
    androidTestImplementation(platform(libs.androidx.compose.bom))
    androidTestImplementation(libs.androidx.compose.ui.test.junit4)
    androidTestImplementation(libs.androidx.espresso.core)
    androidTestImplementation(libs.androidx.junit)
    debugImplementation(libs.androidx.compose.ui.test.manifest)
    debugImplementation(libs.androidx.compose.ui.tooling)
}
