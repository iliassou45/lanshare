package com.example.wifisharinglaptop

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import kotlin.concurrent.thread

/** A newer phone version, as listed in phone.json at the root of the GitHub repo. */
data class PhoneUpdate(val versionCode: Long, val versionName: String, val notes: String,
                       val url: String, val sha256: String, val size: Long)

/**
 * Phone self-update. phone.json (on UPDATE_BASE_URL, GitHub by default) names the newest version and
 * where its APK is; "Update now" downloads it, checks its SHA-256 and hands it to Android's installer.
 * On Android 12+ an update of an app that installed itself can go through without the Install prompt;
 * Android still asks when it wants to (and always the first time).
 */
object Updater {
    var available by mutableStateOf<PhoneUpdate?>(null)
        private set
    /** Short status line for the UI: "Checking…", "Downloading 40%", an error, or null. */
    var status by mutableStateOf<String?>(null)
        private set
    var busy by mutableStateOf(false)
        private set

    private val main = Handler(Looper.getMainLooper())
    private fun ui(block: () -> Unit) = main.post(block)

    fun currentVersion(context: Context): Long =
        context.packageManager.getPackageInfo(context.packageName, 0).longVersionCode

    fun currentName(context: Context): String =
        context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "?"

    /** quiet = the automatic check on start: no "up to date" / error message. */
    fun check(context: Context, quiet: Boolean = false) {
        if (busy) return
        busy = true
        if (!quiet) status = "Checking for updates…"
        val app = context.applicationContext
        thread(isDaemon = true, name = "lanshare-update-check") {
            try {
                val c = URL(BuildConfig.UPDATE_BASE_URL + "phone.json?t=" + System.currentTimeMillis())
                    .openConnection() as HttpURLConnection
                c.connectTimeout = 10_000
                c.readTimeout = 15_000
                c.useCaches = false
                val o = JSONObject(c.inputStream.bufferedReader().readText())
                c.disconnect()
                val u = PhoneUpdate(o.getLong("versionCode"), o.optString("versionName"), o.optString("notes"),
                    o.getString("url"), o.getString("sha256").lowercase(), o.optLong("size", -1))
                val newer = u.versionCode > currentVersion(app)
                ui {
                    available = if (newer) u else null
                    status = if (newer || quiet) null else "LanShare is up to date (${currentName(app)})."
                    busy = false
                }
            } catch (e: Exception) {
                ui { status = if (quiet) null else "Could not check for updates: ${e.message ?: "no connection"}"; busy = false }
            }
        }
    }

    fun install(context: Context) {
        val u = available ?: return
        if (busy) return
        val app = context.applicationContext
        // Android needs "Install unknown apps" for LanShare once; send the user there if it's off.
        if (!app.packageManager.canRequestPackageInstalls()) {
            status = "Allow LanShare to install apps, then tap Update now again."
            context.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + app.packageName))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            return
        }
        busy = true
        status = "Downloading…"
        thread(isDaemon = true, name = "lanshare-update") {
            val apk = File(app.cacheDir, "lanshare-update.apk")
            try {
                download(u, apk)
                ui { status = "Installing… If Google Play Protect asks, tap Scan app, then Install. LanShare closes when it is done: open it again from its icon." }
                val installer = app.packageManager.packageInstaller
                val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
                params.setAppPackageName(app.packageName)
                if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
                val sessionId = installer.createSession(params)
                installer.openSession(sessionId).use { session ->
                    session.openWrite("lanshare.apk", 0, apk.length()).use { out ->
                        apk.inputStream().use { it.copyTo(out, 256 * 1024) }
                        session.fsync(out)
                    }
                    val intent = Intent(app, InstallResultReceiver::class.java)
                    val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
                    val pi = PendingIntent.getBroadcast(app, sessionId, intent, flags)
                    session.commit(pi.intentSender)
                }
                // Google Play Protect may still ask here. If that question is closed, no result ever comes: keep the button usable.
                ui { busy = false }
                // The result arrives in InstallResultReceiver; if the update succeeds, this app restarts.
            } catch (e: Exception) {
                apk.delete()
                ui { status = "Update failed: ${e.message ?: "error"}"; busy = false }
            }
        }
    }

    private fun download(u: PhoneUpdate, dest: File) {
        val c = URL(u.url).openConnection() as HttpURLConnection
        c.connectTimeout = 15_000
        c.readTimeout = 60_000
        c.instanceFollowRedirects = true    // GitHub release assets redirect to their storage host
        val total = if (u.size > 0) u.size else c.contentLengthLong
        val md = MessageDigest.getInstance("SHA-256")
        var got = 0L
        var lastUi = 0L
        c.inputStream.use { input ->
            dest.outputStream().use { out ->
                val buf = ByteArray(256 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    md.update(buf, 0, n)
                    got += n
                    val now = System.currentTimeMillis()
                    if (total > 0 && now - lastUi > 300) {
                        lastUi = now
                        val pct = (got * 100 / total).toInt()
                        ui { status = "Downloading $pct%" }
                    }
                }
            }
        }
        c.disconnect()
        val hash = md.digest().joinToString("") { "%02x".format(it) }
        if (hash != u.sha256) {
            dest.delete()
            throw IllegalStateException("the download was damaged (checksum mismatch). Try again.")
        }
    }

    internal fun onResult(context: Context, intent: Intent) {
        when (val s = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                // Android wants the user to confirm: show its Install screen.
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT)
                if (confirm != null) context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                ui { status = "Tap Install to finish the update." }
            }
            PackageInstaller.STATUS_SUCCESS -> ui { status = "Updated."; available = null; busy = false }
            else -> {
                if (s == PackageInstaller.STATUS_FAILURE_ABORTED) { ui { status = "Update cancelled."; busy = false }; return cleanUp(context) }
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "error $s"
                val hint = if (s == PackageInstaller.STATUS_FAILURE_CONFLICT || s == PackageInstaller.STATUS_FAILURE_INCOMPATIBLE)
                    " The new version is signed differently from this one: uninstall LanShare and install it again once." else ""
                ui { status = "Update failed: $msg.$hint"; busy = false }
            }
        }
        if (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -1) != PackageInstaller.STATUS_PENDING_USER_ACTION) cleanUp(context)
    }

    private fun cleanUp(context: Context) { File(context.cacheDir, "lanshare-update.apk").delete() }
}

class InstallResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = Updater.onResult(context, intent)
}
