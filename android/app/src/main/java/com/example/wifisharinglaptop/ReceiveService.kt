package com.example.wifisharinglaptop

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.PowerManager
import androidx.core.app.NotificationCompat

/** Same as tapping the app icon: brings the running LanShare back. */
internal fun openApp(context: Context): PendingIntent = PendingIntent.getActivity(
    context, 0,
    Intent(context, MainActivity::class.java).setAction(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED),
    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
)

/**
 * "Receive in the background" (off unless the user turns it on). Android pauses an app that is not on screen;
 * this keeps LanShare reachable, with a notification that says so and has a Turn off button.
 */
class ReceiveService : Service() {
    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null

    override fun onBind(intent: Intent?) = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val share = LanShare.get(this)
        if (intent?.action == TURN_OFF) share.updateBackground(false)
        val shown = runCatching { startForeground(3, notification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE) }.isSuccess
        if (!shown || !share.background) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }
        share.start()
        if (wake == null) {
            wake = (getSystemService(Context.POWER_SERVICE) as PowerManager)
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "lanshare:receive").apply { setReferenceCounted(false); acquire() }
            @Suppress("DEPRECATION")
            wifi = (applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager)
                .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "lanshare:receive").apply { setReferenceCounted(false); acquire() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        runCatching { wake?.release() }
        runCatching { wifi?.release() }
        super.onDestroy()
    }

    private fun notification() = NotificationCompat.Builder(this, "running").run {
        (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager)
            .createNotificationChannel(NotificationChannel("running", "Ready to receive", NotificationManager.IMPORTANCE_LOW))
        setSmallIcon(R.drawable.ic_device_phone)
        setContentTitle("LanShare is ready to receive")
        setContentText("Your devices on this Wi-Fi can send files to this phone.")
        setOngoing(true)
        setContentIntent(openApp(this@ReceiveService))
        addAction(0, "Turn off", PendingIntent.getService(this@ReceiveService, 1,
            Intent(this@ReceiveService, ReceiveService::class.java).setAction(TURN_OFF), PendingIntent.FLAG_IMMUTABLE))
        build()
    }

    companion object {
        private const val TURN_OFF = "turn_off"
        /** Call while LanShare is on screen: Android doesn't allow starting this from the background. */
        fun sync(context: Context, on: Boolean) {
            val i = Intent(context, ReceiveService::class.java)
            runCatching { if (on) context.startForegroundService(i) else context.stopService(i) }
        }
    }
}
