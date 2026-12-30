package com.example.wifisharinglaptop

import android.content.ContentUris
import android.content.ContentValues
import android.graphics.Bitmap
import android.util.Size
import android.content.Context
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import android.provider.Settings
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.net.URL
import java.net.URLDecoder
import java.net.URLEncoder
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.Executors
import kotlin.concurrent.thread

/**
 * Android side of LanShare. Speaks the same protocol as lanshare.py on the laptops:
 *  - discovery: UDP JSON "hello" broadcast on port 41818 every 2 s, peers answer directly
 *  - transfer:  HTTP PUT /upload?name=..&from=.. with the raw file as the body, on TCP 41817
 *  - GET /hello for adding a device by IP
 *  - asking first: POST /offer?from=.. with {"files":[{name,size}]}; the receiver holds the request until
 *    its user taps Accept (200) or Decline (403), or OFFER_WAIT_MS passes (408). Older receivers answer 404.
 *  - continuing after a lost connection: every file has a random "tid"; GET /partial?tid= says how much arrived,
 *    the rest is sent with offset=, and POST /discard?tid= drops it when the sender cancels
 *  - text and links (1.8.0, laptops 1.6.0): POST /text?from=&id= with {"text":"..."} and the X-LanShare-Key header.
 *    It is shown, not asked about; from a trusted device it also goes to the clipboard. Older devices answer
 *    404 (phone) or 403 "forbidden" (laptop).
 */
const val APP = "lanshare/1"
const val HTTP_PORT = 41817
const val DISCOVERY_PORT = 41818
private const val PEER_TIMEOUT_MS = 8_000L
private const val BUF = 256 * 1024
private const val OFFER_WAIT_MS = 90_000L
private const val APPROVE_MS = 300_000L
private const val OFFER_CHANNEL = "offers"
/** Longest text that can be sent or received, in characters. */
const val TEXT_MAX = 100_000
/** Seconds to wait between tries when the connection drops while sending. */
private val RETRY_SECS = intArrayOf(2, 3, 5, 8, 15, 15, 30, 30)

/** Someone wants to send this phone files; shown as an Accept / Decline dialog. */
data class Offer(val id: String, val ip: String, val from: String, val files: List<Pair<String, Long>>, val created: Long,
                 /** The sender's id and the hash of its secret key; null when it can't be trusted (older LanShare). */
                 val senderId: String? = null, val keyHash: String? = null) {
    val total: Long get() = files.sumOf { maxOf(it.second, 0L) }
}

/** A device whose files are accepted without asking. Ids are announced to the whole Wi-Fi, so the sender also
 *  proves itself with a secret it made up for this phone (X-LanShare-Key header); only its hash is kept here. */
data class Trusted(val id: String, val name: String, val keyHash: String)

/** Files picked on this phone, waiting for "Send to X?" to be confirmed. */
data class PendingSend(val uris: List<Uri>, val peer: Peer, val names: List<String>, val total: Long,
                       /** Set when a whole folder was picked: its name, and each file's path inside it ("Trip/day 1/a.jpg"). */
                       val folder: String? = null, val sizes: List<Long>? = null)

/** Text that arrived and is waiting to be shown. copied = it was put on the clipboard (trusted sender). */
data class IncomingText(val key: String, val from: String, val text: String, val copied: Boolean, val chatKey: String)

/** What another app handed to LanShare with its Share button: files, or else a text or link. */
data class Shared(val uris: List<Uri>, val text: String?)

/** First line of a text, shortened: how it shows up in lists. */
fun textTitle(text: String): String {
    val line = text.lineSequence().map { it.trim() }.firstOrNull { it.isNotEmpty() } ?: return "(empty text)"
    return if (line.length > 80) line.take(80) + "…" else line
}

fun isLink(text: String): Boolean = text.trim().let { t ->
    (t.startsWith("http://", true) || t.startsWith("https://", true)) && t.none { it.isWhitespace() }
}

/** device is "laptop", "phone", or "unknown" (older LanShare versions don't say). */
data class Peer(val id: String, val name: String, val ip: String, val port: Int, val lastSeen: Long, val device: String = "unknown")

data class Transfer(
    val key: String,
    val name: String,
    val other: String,
    val incoming: Boolean,
    val done: Long,
    val total: Long,
    val startedAt: Long,
    val status: Status,
    val error: String? = null,
    /** extra status text while waiting, e.g. "waiting for OMEN new to accept" */
    val note: String? = null,
    /** content:// address of the file (the saved copy for received files, the original for sent ones) */
    val uri: String? = null,
    /** Set for a message (text or link) instead of a file; [name] is then its first line. */
    val text: String? = null,
    /** The other device's id, for messages: keeps one conversation per device even if it is renamed. */
    val peerId: String? = null,
    /** False for a received file until it is opened: it shows "New" until then. */
    val opened: Boolean = true,
) {
    /** Which conversation a message belongs to. */
    val chatKey: String get() = peerId?.ifEmpty { null } ?: "name:$other"
    enum class Status { WAITING, RUNNING, DONE, FAILED }
    val fraction: Float get() = if (total > 0) (done.toFloat() / total).coerceIn(0f, 1f) else 0f
    val bytesPerSec: Double get() {
        val secs = (System.currentTimeMillis() - startedAt) / 1000.0
        return if (secs > 0.2) done / secs else 0.0
    }
}

class LanShare private constructor(private val context: Context) {
    companion object {
        private var instance: LanShare? = null
        /** The one running LanShare, shared by the screen and ReceiveService. Main thread only. */
        fun get(context: Context): LanShare = instance ?: LanShare(context.applicationContext).also { instance = it }
    }

    private val prefs = context.getSharedPreferences("lanshare", Context.MODE_PRIVATE)
    /** Kept across restarts, so laptops that "always accept" this phone still recognise it. */
    val id: String = prefs.getString("device_id", null)
        ?: UUID.randomUUID().toString().replace("-", "").take(12).also { prefs.edit().putString("device_id", it).apply() }
    /** Shown to other devices: the name set in Settings, otherwise the phone's own name. */
    var name by mutableStateOf(prefs.getString("name", null) ?: deviceName())
        private set
    fun rename(new: String) {
        val n = new.filter { it.code >= 32 }.trim().take(40)
        prefs.edit().apply { if (n.isEmpty()) remove("name") else putString("name", n) }.apply()
        name = n.ifEmpty { deviceName() }
    }
    /** "system", "light" or "dark". */
    var theme by mutableStateOf(prefs.getString("theme", null) ?: "system")
        private set
    fun updateTheme(t: String) { theme = t; prefs.edit().putString("theme", t).apply() }
    var port by mutableStateOf(HTTP_PORT)
        private set
    var myIp by mutableStateOf("")
        private set
    var receiving by mutableStateOf(prefs.getBoolean("receiving", true))
        private set
    fun updateReceiving(on: Boolean) { receiving = on; prefs.edit().putBoolean("receiving", on).apply() }
    /** When on, LanShare laptops on this Wi-Fi may list and download this phone's photos, videos and received files. */
    var browsable by mutableStateOf(prefs.getBoolean("browsable", false))
        private set
    fun updateBrowsable(on: Boolean) { browsable = on; prefs.edit().putBoolean("browsable", on).apply() }
    /** When on, ReceiveService keeps LanShare running while another app is open or the screen is off. */
    var background by mutableStateOf(prefs.getBoolean("background", false))
        private set
    fun updateBackground(on: Boolean) { background = on; prefs.edit().putBoolean("background", on).apply(); stopIfUnused() }
    private var screens = 0
    fun attach() { screens++; start() }
    fun detach() { screens--; stopIfUnused() }
    private fun stopIfUnused() { if (screens <= 0 && !background) { stop(); if (instance === this) instance = null } }

    // ------------------------------------------------------------------ trusted devices
    val trusted = mutableStateMapOf<String, Trusted>().apply {
        val o = runCatching { JSONObject(prefs.getString("trusted", null) ?: "{}") }.getOrDefault(JSONObject())
        for (k in o.keys()) o.optJSONObject(k)?.let { put(k, Trusted(k, it.optString("name"), it.optString("key"))) }
    }
    private fun saveTrusted() {
        val o = JSONObject()
        trusted.values.forEach { o.put(it.id, JSONObject().put("name", it.name).put("key", it.keyHash)) }
        prefs.edit().putString("trusted", o.toString()).apply()
    }
    fun untrust(id: String) { trusted.remove(id); approved.clear(); saveTrusted() }
    private fun isTrusted(id: String?, keyHash: String?): Boolean {
        val t = trusted[id ?: return false] ?: return false
        return keyHash != null && MessageDigest.isEqual(t.keyHash.toByteArray(), keyHash.toByteArray())
    }
    private fun keyHash(headers: Map<String, String>): String? = headers["x-lanshare-key"]?.takeIf { it.length in 32..128 }
        ?.let { k -> MessageDigest.getInstance("SHA-256").digest(k.toByteArray()).joinToString("") { "%02x".format(it) } }
    /** The secret this phone shows to one device, made the first time we send to it. */
    @Synchronized private fun sendKey(peerId: String): String = prefs.getString("send_key_$peerId", null)
        ?: ByteArray(32).also { java.security.SecureRandom().nextBytes(it) }.joinToString("") { "%02x".format(it) }
            .also { prefs.edit().putString("send_key_$peerId", it).apply() }

    var selectedPeer by mutableStateOf<String?>(null)
    val peers = mutableStateMapOf<String, Peer>()
    val transfers = mutableStateListOf<Transfer>()
    /** Incoming offers waiting for the user's answer (first one is shown). */
    val offers = mutableStateListOf<Offer>()
    var pendingSend by mutableStateOf<PendingSend?>(null)
        private set
    /** Texts that arrived, shown one at a time until the user closes them. */
    val texts = mutableStateListOf<IncomingText>()
    /** Conversation key -> time of the newest message the user has seen there. */
    val readAt = mutableStateMapOf<String, Long>().apply {
        val o = runCatching { JSONObject(prefs.getString("read", null) ?: "{}") }.getOrDefault(JSONObject())
        for (k in o.keys()) put(k, o.optLong(k))
    }
    fun markRead(key: String, time: Long) {
        if ((readAt[key] ?: 0L) >= time) return
        readAt[key] = time
        prefs.edit().putString("read", JSONObject(readAt.toMap() as Map<*, *>).toString()).apply()
        texts.removeAll { it.chatKey == key }
        notifications().cancel(4)
    }
    /** The conversation on screen, if any: its new messages need no notice. */
    var openChat by mutableStateOf<String?>(null)
    /** Files or text handed over by another app's Share button, until a device is picked or it is cancelled. */
    var shared by mutableStateOf<Shared?>(null)
    /** Set by MainActivity: when false, an incoming offer also posts a notification. */
    @Volatile var inForeground = false
        set(on) { field = on; if (on) { arrived.clear(); notifications().cancel(2) } }
    private val answers = ConcurrentHashMap<String, Pair<CountDownLatch, BooleanArray>>()
    private val approved = ConcurrentHashMap<String, Long>()

    private val main = Handler(Looper.getMainLooper())
    private val sender = Executors.newSingleThreadExecutor()
    private val manual = mutableSetOf<Pair<String, Int>>()
    @Volatile private var running = false
    private var server: ServerSocket? = null
    private var udp: DatagramSocket? = null
    private var multicastLock: WifiManager.MulticastLock? = null
    private val historyFile = File(context.filesDir, "history.json")

    init { loadHistory() }

    private fun ui(block: () -> Unit) = main.post(block)

    // ------------------------------------------------------------------ lifecycle
    fun start() {
        if (running) return
        running = true
        val wifi = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        multicastLock = wifi.createMulticastLock("lanshare").apply { setReferenceCounted(false); acquire() }
        thread(name = "lanshare-http", isDaemon = true) { serve() }
        thread(name = "lanshare-udp", isDaemon = true) { listen() }
        thread(name = "lanshare-announce", isDaemon = true) { announce() }
    }

    fun stop() {
        running = false
        runCatching { server?.close() }
        runCatching { udp?.close() }
        runCatching { multicastLock?.release() }
    }

    // ------------------------------------------------------------------ discovery
    private fun hello(kind: String) = JSONObject()
        .put("app", APP).put("kind", kind).put("id", id).put("name", name).put("port", port).put("device", "phone")
        .toString().toByteArray()

    private fun listen() {
        val sock = try {
            DatagramSocket(null).apply {
                reuseAddress = true
                broadcast = true
                bind(InetSocketAddress(DISCOVERY_PORT))
            }
        } catch (e: IOException) {
            return
        }
        udp = sock
        val buf = ByteArray(4096)
        while (running) {
            val pkt = DatagramPacket(buf, buf.size)
            try {
                sock.receive(pkt)
                val msg = JSONObject(String(pkt.data, 0, pkt.length))
                if (msg.optString("app") != APP || msg.optString("id") == id) continue
                val ip = pkt.address.hostAddress ?: continue
                addPeer(msg.getString("id"), msg.optString("name", "?"), ip, msg.optInt("port", HTTP_PORT), msg.optString("device"))
                if (msg.optString("kind") == "hello") {
                    val reply = hello("reply")
                    sock.send(DatagramPacket(reply, reply.size, pkt.address, DISCOVERY_PORT))
                }
            } catch (e: Exception) {
                if (!running) return
            }
        }
    }

    private fun announce() {
        while (running) {
            val ips = localIpv4()
            ui { myIp = ips.firstOrNull()?.first?.hostAddress ?: "" }
            val targets = mutableSetOf<InetAddress>(InetAddress.getByName("255.255.255.255"))
            ips.mapNotNullTo(targets) { it.second }
            val data = hello("hello")
            udp?.let { s ->
                for (t in targets) runCatching { s.send(DatagramPacket(data, data.size, t, DISCOVERY_PORT)) }
            }
            synchronized(manual) { manual.toList() }.forEach { (ip, p) -> probe(ip, p) }
            val now = System.currentTimeMillis()
            ui {
                peers.keys.filter { now - (peers[it]?.lastSeen ?: 0) > PEER_TIMEOUT_MS }.forEach { peers.remove(it) }
                if (selectedPeer != null && selectedPeer !in peers) selectedPeer = null
                if (selectedPeer == null && peers.size == 1) selectedPeer = peers.keys.first()
            }
            Thread.sleep(2000)
        }
    }

    /** (address, broadcast address) for every IPv4 interface that is up: Wi-Fi, hotspot, etc. */
    private fun localIpv4(): List<Pair<InetAddress, InetAddress?>> = try {
        NetworkInterface.getNetworkInterfaces().toList()
            .filter { it.isUp && !it.isLoopback }
            .flatMap { it.interfaceAddresses }
            .filter { it.address is Inet4Address }
            .map { it.address to it.broadcast }
    } catch (e: Exception) {
        emptyList()
    }

    private fun addPeer(pid: String, pname: String, ip: String, pport: Int, device: String = "") = ui {
        val kind = if (device == "laptop" || device == "phone") device else "unknown"
        peers[pid] = Peer(pid, pname, ip, pport, System.currentTimeMillis(), kind)
        if (selectedPeer == null && peers.size == 1) selectedPeer = pid
    }

    fun addManual(input: String) {
        val text = input.trim()
        if (text.isEmpty()) return
        val ip = text.substringBefore(":")
        val p = text.substringAfter(":", "").toIntOrNull() ?: HTTP_PORT
        synchronized(manual) { manual.add(ip to p) }
        thread(isDaemon = true) { probe(ip, p) }
    }

    private fun probe(ip: String, p: Int) {
        try {
            val c = URL("http://$ip:$p/hello").openConnection() as HttpURLConnection
            c.connectTimeout = 2000
            c.readTimeout = 2000
            val info = JSONObject(c.inputStream.bufferedReader().readText())
            c.disconnect()
            if (info.optString("app") == APP && info.optString("id") != id) addPeer(info.getString("id"), info.optString("name", ip), ip, p, info.optString("device"))
        } catch (_: Exception) {
        }
    }

    // ------------------------------------------------------------------ receiving
    private fun serve() {
        val candidates = listOf(HTTP_PORT) + (HTTP_PORT + 2 until HTTP_PORT + 40 step 2) + 0
        val ss = candidates.firstNotNullOfOrNull { p -> runCatching { ServerSocket(p) }.getOrNull() } ?: return
        server = ss
        ui { port = ss.localPort }
        while (running) {
            val s = try { ss.accept() } catch (e: IOException) { return }
            thread(isDaemon = true) { runCatching { handle(s) }; runCatching { s.close() } }
        }
    }

    private fun readLine(input: InputStream): String? {
        val out = ByteArrayOutputStream()
        while (true) {
            val b = input.read()
            if (b == -1) return if (out.size() == 0) null else out.toString("UTF-8")
            if (b == '\n'.code) return out.toString("UTF-8").trimEnd('\r')
            out.write(b)
            if (out.size() > 16 * 1024) return null
        }
    }

    private fun respond(s: Socket, code: Int, body: JSONObject) {
        val bytes = body.toString().toByteArray()
        val reason = when (code) { 200 -> "OK"; 403 -> "Forbidden"; 404 -> "Not Found"; 500 -> "Server Error"; else -> "Bad Request" }
        val head = "HTTP/1.1 $code $reason\r\nContent-Type: application/json\r\n" +
            "Content-Length: ${bytes.size}\r\nConnection: close\r\n\r\n"
        s.getOutputStream().apply { write(head.toByteArray()); write(bytes); flush() }
    }

    private fun handle(s: Socket) {
        s.soTimeout = 120_000
        val input = BufferedInputStream(s.getInputStream(), BUF)
        val request = readLine(input) ?: return
        val headers = mutableMapOf<String, String>()
        while (true) {
            val line = readLine(input) ?: return
            if (line.isEmpty()) break
            val i = line.indexOf(':')
            if (i > 0) headers[line.substring(0, i).trim().lowercase()] = line.substring(i + 1).trim()
        }
        val parts = request.split(" ")
        if (parts.size < 2) return
        val method = parts[0]
        val path = parts[1].substringBefore("?")
        val query = parts[1].substringAfter("?", "").split("&").filter { it.contains("=") }.associate {
            URLDecoder.decode(it.substringBefore("="), "UTF-8") to URLDecoder.decode(it.substringAfter("="), "UTF-8")
        }
        when {
            path == "/hello" -> respond(s, 200, JSONObject().put("app", APP).put("id", id).put("name", name).put("device", "phone"))
            path == "/upload" && (method == "PUT" || method == "POST") -> receive(s, input, headers, query)
            path == "/offer" && method == "POST" -> receiveOffer(s, input, headers, query)
            path == "/text" && method == "POST" -> receiveText(s, input, headers, query)
            path == "/partial" -> reportPartial(s, query)
            path == "/discard" && method == "POST" -> discardPartial(s, query)
            path.startsWith("/browse/") && method == "GET" -> browse(s, path, query)
            else -> respond(s, 404, JSONObject().put("error", "not found"))
        }
    }

    /** A file that is arriving, or that stopped half-way and can be continued by whoever knows its tid. */
    private class Partial(val uri: Uri, val key: String, val shown: String, val total: Long, @Volatile var socket: Socket?)

    private val partials = ConcurrentHashMap<String, Partial>()
    private val doneTids: MutableSet<String> = ConcurrentHashMap.newKeySet()
    private val cancelledTids: MutableSet<String> = ConcurrentHashMap.newKeySet()

    private fun tidOf(q: Map<String, String>): String? = q["tid"]?.takeIf { it.matches(Regex("[A-Za-z0-9]{16,64}")) }

    private fun sizeOf(uri: Uri): Long =
        runCatching { context.contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize } ?: 0L }.getOrDefault(0L)

    /** Ends that transfer if it still hangs on a dead connection. null = unknown, or it could not be stopped. */
    private fun stopPartial(tid: String): Partial? {
        val p = partials[tid] ?: return null
        runCatching { p.socket?.close() }
        repeat(50) { if (p.socket != null) Thread.sleep(100) }
        return partials[tid]?.takeIf { it.socket == null }
    }

    private fun reportPartial(s: Socket, q: Map<String, String>) {
        val tid = tidOf(q) ?: return respond(s, 400, JSONObject().put("error", "bad id"))
        if (tid in doneTids) return respond(s, 200, JSONObject().put("ok", true).put("done", true))
        respond(s, 200, JSONObject().put("ok", true).put("got", stopPartial(tid)?.let { sizeOf(it.uri) } ?: 0L))
    }

    private fun discardPartial(s: Socket, q: Map<String, String>) {
        tidOf(q)?.let { tid ->
            cancelledTids.add(tid)
            stopPartial(tid)?.let { p ->
                partials.remove(tid)
                runCatching { context.contentResolver.delete(p.uri, null, null) }
                update(p.key) { it.copy(status = Transfer.Status.FAILED, error = "cancelled by the sender") }
            }
        }
        respond(s, 200, JSONObject().put("ok", true))
    }

    /** Say no so that the sender sees why: hanging up while it is still sending looks like lost Wi-Fi. */
    private fun refuse(s: Socket, input: InputStream, length: Long, code: Int, error: String) {
        runCatching {
            val buf = ByteArray(BUF)
            val end = System.currentTimeMillis() + 5000
            var left = length
            while (left > 0 && System.currentTimeMillis() < end) {
                val n = input.read(buf, 0, minOf(buf.size.toLong(), left).toInt())
                if (n < 0) break
                left -= n
            }
        }
        respond(s, code, JSONObject().put("error", error))
    }

    private fun receive(s: Socket, input: InputStream, headers: Map<String, String>, q: Map<String, String>) {
        val length = headers["content-length"]?.toLongOrNull()?.takeIf { it >= 0 }
            ?: return respond(s, 400, JSONObject().put("error", "missing length"))
        if (!receiving) return refuse(s, input, length, 403, "receiving is turned off")
        val offset = q["offset"]?.toLongOrNull() ?: 0L
        val total = q["total"]?.toLongOrNull() ?: length
        if (offset < 0 || offset + length != total) return refuse(s, input, length, 400, "bad size")
        val tid = tidOf(q)
        val from = (q["from"] ?: s.inetAddress.hostAddress ?: "?").take(64)
        val ip = s.inetAddress.hostAddress ?: "?"
        val resolver = context.contentResolver
        val file: Partial
        if (offset > 0) {                       // the rest of a file that was interrupted: no need to ask again
            val p = tid?.let { partials[it] }
            if (p == null || p.socket != null || p.total != total || sizeOf(p.uri) != offset)
                return refuse(s, input, length, 409, "can't continue this file")
            p.socket = s
            file = p
            update(p.key) { it.copy(done = offset, status = Transfer.Status.RUNNING, error = null) }
        } else {
            val parts = safeParts(q["name"] ?: "file")
            val fileName = parts.last()
            // Part of a folder ("Trip/day 1/a.jpg"): recreate it under Download/LanShare. The first file of a
            // transfer picks the folder name ("Trip", or "Trip (1)" if a Trip folder is already there).
            var relDir = "Download/LanShare"
            var shown = fileName
            if (parts.size > 1) {
                val top = synchronized(batchDirs) {
                    batchDirs.getOrPut(Triple(ip, q["batch"] ?: "", parts[0])) { freeFolderName(parts[0]) }
                }
                relDir = (listOf("Download/LanShare", top) + parts.subList(1, parts.size - 1)).joinToString("/")
                shown = (listOf(top) + parts.drop(1)).joinToString("/")
            }
            if ((approved[ip] ?: 0L) < System.currentTimeMillis()) {   // older sender that didn't ask first
                if (askUser(ip, from, listOf(shown to total), q["id"], keyHash(headers)) != true)
                    return refuse(s, input, length, 403, "$name did not accept the files")
            }
            approved[ip] = System.currentTimeMillis() + APPROVE_MS
            if (tid != null) stopPartial(tid)?.let { old ->            // starts over: drop the earlier attempt
                partials.remove(tid)
                runCatching { resolver.delete(old.uri, null, null) }
                ui { transfers.removeAll { it.key == old.key } }
            }
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, fileName)
                put(MediaStore.Downloads.RELATIVE_PATH, relDir)
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: return refuse(s, input, length, 400, "cannot create file")
            file = Partial(uri, UUID.randomUUID().toString(), shown, total, s)
            if (tid != null) partials[tid] = file
            val start = System.currentTimeMillis()
            ui { transfers.add(0, Transfer(file.key, shown, from, true, 0, total, start, Transfer.Status.RUNNING, uri = uri.toString(), opened = false)) }
        }
        var got = offset
        var lastUi = 0L
        s.soTimeout = 60_000
        try {
            resolver.openOutputStream(file.uri, if (offset > 0) "wa" else "w")!!.use { out ->
                val buf = ByteArray(BUF)
                while (got < total) {
                    val n = input.read(buf, 0, minOf(buf.size.toLong(), total - got).toInt())
                    if (n < 0) break
                    out.write(buf, 0, n)
                    got += n
                    val now = System.currentTimeMillis()
                    if (now - lastUi > 200) { lastUi = now; val g = got; update(file.key) { it.copy(done = g) } }
                }
            }
        } catch (_: IOException) {
            got = -1
        }
        if (got != total) {
            val keep = tid != null && tid !in cancelledTids
            if (!keep) { tid?.let { partials.remove(it) }; runCatching { resolver.delete(file.uri, null, null) } }
            update(file.key) { it.copy(status = Transfer.Status.FAILED, error = if (tid != null && !keep) "cancelled by the sender" else "connection lost") }
            file.socket = null                  // last: from here on it may be continued
            return runCatching { respond(s, 400, JSONObject().put("error", "incomplete")) }.let { }
        }
        resolver.update(file.uri, ContentValues().apply { put(MediaStore.Downloads.IS_PENDING, 0) }, null, null)
        if (tid != null) { doneTids.add(tid); partials.remove(tid) }
        file.socket = null
        approved[ip] = System.currentTimeMillis() + APPROVE_MS     // the next file may follow a very long one
        update(file.key) { it.copy(done = total, status = Transfer.Status.DONE) }
        if (!inForeground) notifyArrived(from, file.shown)
        respond(s, 200, JSONObject().put("ok", true).put("saved_as", file.shown.substringAfterLast('/')))
    }

    // ------------------------------------------------------------------ text and links
    private fun receiveText(s: Socket, input: InputStream, headers: Map<String, String>, q: Map<String, String>) {
        val length = headers["content-length"]?.toIntOrNull() ?: -1
        if (length !in 1..(4 * TEXT_MAX + 1024)) return refuse(s, input, maxOf(length, 0).toLong(), 400, "bad text")
        val buf = ByteArray(length)
        var got = 0
        while (got < length) { val n = input.read(buf, got, length - got); if (n < 0) break; got += n }
        val text = runCatching { JSONObject(String(buf, 0, got)).optString("text") }.getOrNull()
            ?.takeIf { it.isNotEmpty() && it.length <= TEXT_MAX } ?: return respond(s, 400, JSONObject().put("error", "bad text"))
        if (!receiving) return respond(s, 403, JSONObject().put("error", "receiving is turned off"))
        val from = (q["from"] ?: s.inetAddress.hostAddress ?: "?").take(64)
        val sid = q["id"]?.takeIf { it.matches(Regex("[A-Za-z0-9-]{6,64}")) }
        val copied = isTrusted(sid, keyHash(headers)) && copyText(text)
        val key = UUID.randomUUID().toString()
        val now = System.currentTimeMillis()
        ui {
            val t = Transfer(key, textTitle(text), from, true, text.length.toLong(), text.length.toLong(), now,
                Transfer.Status.DONE, text = text, peerId = sid)
            transfers.add(0, t)
            saveHistory()
            texts.add(IncomingText(key, from, text, copied, t.chatKey))
            while (texts.size > 20) texts.removeAt(0)
        }
        if (!inForeground) notifyText(from, text, copied)
        respond(s, 200, JSONObject().put("ok", true).put("copied", copied))
    }

    /** Put text on the phone's clipboard. */
    fun copyText(text: String): Boolean = runCatching {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
        cm.setPrimaryClip(android.content.ClipData.newPlainText("LanShare", text))
    }.isSuccess

    fun closeText(key: String) { texts.removeAll { it.key == key }; notifications().cancel(4) }

    private fun notifyText(from: String, text: String, copied: Boolean) {
        runCatching {
            notifications().createNotificationChannel(android.app.NotificationChannel("arrived", "Received files", android.app.NotificationManager.IMPORTANCE_DEFAULT))
            notifications().notify(4, androidx.core.app.NotificationCompat.Builder(context, "arrived")
                .setSmallIcon(R.drawable.ic_text)
                .setContentTitle("Message from $from" + if (copied) " (copied)" else "")
                .setContentText(textTitle(text))
                .setStyle(androidx.core.app.NotificationCompat.BigTextStyle().bigText(text.take(1000)))
                .setAutoCancel(true).setContentIntent(openApp(context)).build())
        }
    }

    /** Send a text or link. It shows up in the transfer list like a file. */
    fun sendText(peer: Peer, text: String) {
        if (text.isBlank()) return
        val key = UUID.randomUUID().toString()
        val size = text.length.toLong()
        transfers.add(0, Transfer(key, textTitle(text), peer.name, false, 0, size, System.currentTimeMillis(),
            Transfer.Status.WAITING, note = "sending…", text = text, peerId = peer.id))
        thread(isDaemon = true) {
            val error = try {
                val body = JSONObject().put("text", text.take(TEXT_MAX)).toString().toByteArray()
                val c = URL("http://${peer.ip}:${peer.port}/text?from=" + URLEncoder.encode(name, "UTF-8") + "&id=" + id).openConnection() as HttpURLConnection
                c.requestMethod = "POST"
                c.doOutput = true
                c.connectTimeout = 5000
                c.readTimeout = 20_000
                c.setFixedLengthStreamingMode(body.size)
                c.setRequestProperty("Content-Type", "application/json")
                c.setRequestProperty("X-LanShare-Key", sendKey(peer.id))
                c.outputStream.use { it.write(body) }
                val code = c.responseCode
                val reply = runCatching { (if (code == 200) c.inputStream else c.errorStream).bufferedReader().readText() }.getOrDefault("")
                c.disconnect()
                val why = runCatching { JSONObject(reply).optString("error") }.getOrNull()?.ifEmpty { null }
                when {
                    code == 200 -> null
                    code == 404 || (code == 403 && why == "forbidden") -> "${peer.name} needs a newer LanShare to receive messages"
                    else -> why ?: "not accepted ($code)"
                }
            } catch (e: Exception) {
                "could not reach ${peer.name}: ${e.message ?: "error"}"
            }
            update(key) {
                if (error == null) it.copy(done = size, status = Transfer.Status.DONE, note = null)
                else it.copy(status = Transfer.Status.FAILED, error = error, note = null)
            }
        }
    }

    /** The user picked a device for what another app shared: send it straight away. */
    fun sendShared(peer: Peer) {
        val s = shared ?: return
        shared = null
        selectedPeer = peer.id
        if (s.uris.isEmpty()) { sendText(peer, s.text ?: return); return }
        val info = s.uris.map { describe(it) }
        pendingSend = PendingSend(s.uris, peer, info.map { it.first }, info.sumOf { maxOf(it.second, 0L) })
        confirmSend()
    }

    // ------------------------------------------------------------------ asking before receiving
    private fun receiveOffer(s: Socket, input: InputStream, headers: Map<String, String>, q: Map<String, String>) {
        val length = (headers["content-length"]?.toIntOrNull() ?: 0).coerceIn(0, 1 shl 20)
        val buf = ByteArray(length)
        var got = 0
        while (got < length) { val n = input.read(buf, got, length - got); if (n < 0) break; got += n }
        val files = runCatching {
            val arr = JSONObject(String(buf, 0, got)).optJSONArray("files") ?: JSONArray()
            (0 until minOf(arr.length(), 10_000)).map { i ->
                val o = arr.getJSONObject(i); o.optString("name", "file").take(200) to o.optLong("size", -1L)
            }
        }.getOrElse { return respond(s, 400, JSONObject().put("error", "bad offer")) }
        if (!receiving) return respond(s, 403, JSONObject().put("error", "receiving is turned off"))
        val from = (q["from"] ?: s.inetAddress.hostAddress ?: "?").take(64)
        when (askUser(s.inetAddress.hostAddress ?: "?", from, files.ifEmpty { listOf("files" to -1L) }, q["id"], keyHash(headers))) {
            true -> respond(s, 200, JSONObject().put("ok", true))
            false -> respond(s, 403, JSONObject().put("error", "$name declined"))
            null -> respond(s, 408, JSONObject().put("error", "no answer from $name"))
        }
    }

    /** Show Accept / Decline and wait for it. true = accepted, false = declined, null = no answer. */
    private fun askUser(ip: String, from: String, files: List<Pair<String, Long>>, senderId: String?, keyHash: String?): Boolean? {
        val sid = senderId?.takeIf { it.matches(Regex("[A-Za-z0-9-]{6,64}")) }
        if (isTrusted(sid, keyHash)) { approved[ip] = System.currentTimeMillis() + APPROVE_MS; return true }
        val offer = Offer(UUID.randomUUID().toString().take(12), ip, from, files, System.currentTimeMillis(), sid, keyHash)
        val latch = CountDownLatch(1)
        val result = BooleanArray(1)
        answers[offer.id] = latch to result
        ui { offers.add(offer) }
        if (!inForeground) notifyOffer(offer)
        val answered = latch.await(OFFER_WAIT_MS, TimeUnit.MILLISECONDS)
        answers.remove(offer.id)
        ui { offers.removeAll { it.id == offer.id } }
        cancelOfferNotification()
        if (answered && result[0]) approved[ip] = System.currentTimeMillis() + APPROVE_MS
        return if (answered) result[0] else null
    }

    /** always = also accept this sender's files without asking from now on. */
    fun answerOffer(id: String, accept: Boolean, always: Boolean = false) {
        val o = offers.firstOrNull { it.id == id }
        if (accept && always && o?.senderId != null && o.keyHash != null) {
            trusted[o.senderId] = Trusted(o.senderId, o.from, o.keyHash)
            saveTrusted()
        }
        offers.removeAll { it.id == id }
        answers[id]?.let { (latch, result) -> result[0] = accept; latch.countDown() }
    }

    private fun notifyOffer(o: Offer) {
        runCatching {
            val nm = androidx.core.app.NotificationManagerCompat.from(context)
            if (Build.VERSION.SDK_INT >= 26) {
                val ch = android.app.NotificationChannel(OFFER_CHANNEL, "Incoming files", android.app.NotificationManager.IMPORTANCE_HIGH)
                (context.getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager).createNotificationChannel(ch)
            }
            val n = o.files.size
            val note = androidx.core.app.NotificationCompat.Builder(context, OFFER_CHANNEL)
                .setSmallIcon(R.drawable.ic_device_phone)
                .setContentTitle("${o.from} wants to send you $n file${if (n == 1) "" else "s"}")
                .setContentText("Tap to accept or decline")
                .setPriority(androidx.core.app.NotificationCompat.PRIORITY_HIGH)
                .setCategory(androidx.core.app.NotificationCompat.CATEGORY_MESSAGE)
                .setAutoCancel(true)
                .setContentIntent(openApp(context))   // the dialog is waiting there
                .build()
            nm.notify(1, note)
        }
    }

    private fun notifications() = context.getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
    private val arrived = java.util.Collections.synchronizedList(mutableListOf<String>())

    /** "3 files from OMEN new": files came in while LanShare was not on screen. */
    private fun notifyArrived(from: String, name: String) {
        runCatching {
            arrived.add(name)
            notifications().createNotificationChannel(android.app.NotificationChannel("arrived", "Received files", android.app.NotificationManager.IMPORTANCE_DEFAULT))
            val n = arrived.size
            notifications().notify(2, androidx.core.app.NotificationCompat.Builder(context, "arrived")
                .setSmallIcon(R.drawable.ic_device_phone)
                .setContentTitle(if (n == 1) "Received from $from" else "$n files received")
                .setContentText(name).setOnlyAlertOnce(true).setAutoCancel(true).setContentIntent(openApp(context)).build())
        }
    }

    private fun cancelOfferNotification() {
        runCatching { androidx.core.app.NotificationManagerCompat.from(context).cancel(1) }
    }

    // ------------------------------------------------------------------ browsing (laptop looks at this phone)
    private fun collection(kind: String?): Uri? = when (kind) {
        "images" -> MediaStore.Images.Media.EXTERNAL_CONTENT_URI
        "videos" -> MediaStore.Video.Media.EXTERNAL_CONTENT_URI
        "received" -> MediaStore.Downloads.EXTERNAL_CONTENT_URI
        else -> null
    }

    private fun browse(s: Socket, path: String, q: Map<String, String>) {
        if (!browsable) return respond(s, 403, JSONObject().put("error",
            "Browsing is off. On the phone, open LanShare and turn on \"Let laptops browse this phone\"."))
        // Only LanShare devices this phone has discovered may browse.
        val ip = s.inetAddress.hostAddress
        if (peers.values.none { it.ip == ip }) return respond(s, 403, JSONObject().put("error", "unknown device"))
        val kind = q["kind"]
        val base = collection(kind) ?: return respond(s, 404, JSONObject().put("error", "unknown kind"))
        // Received files live in Downloads/LanShare; only list those, not the whole Downloads folder.
        val sel = if (kind == "received") "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ?" else null
        val args = if (kind == "received") arrayOf("Download/LanShare%") else null
        try {
            when (path) {
                "/browse/list" -> {
                    val offset = q["offset"]?.toIntOrNull()?.coerceAtLeast(0) ?: 0
                    val limit = (q["limit"]?.toIntOrNull() ?: 60).coerceIn(1, 200)
                    val cols = arrayOf(MediaStore.MediaColumns._ID, MediaStore.MediaColumns.DISPLAY_NAME,
                        MediaStore.MediaColumns.SIZE, MediaStore.MediaColumns.DATE_MODIFIED, MediaStore.MediaColumns.MIME_TYPE)
                    val items = JSONArray()
                    var total = 0
                    context.contentResolver.query(base, cols, sel, args, "${MediaStore.MediaColumns.DATE_MODIFIED} DESC")?.use { c ->
                        total = c.count
                        if (c.moveToPosition(offset)) {
                            do {
                                items.put(JSONObject().put("id", c.getLong(0)).put("name", c.getString(1) ?: "file")
                                    .put("size", c.getLong(2)).put("date", c.getLong(3))
                                    .put("mime", c.getString(4) ?: "application/octet-stream"))
                            } while (items.length() < limit && c.moveToNext())
                        }
                    }
                    respond(s, 200, JSONObject().put("items", items).put("total", total))
                }
                "/browse/thumb" -> {
                    val id = q["id"]?.toLongOrNull() ?: return respond(s, 400, JSONObject().put("error", "bad id"))
                    val bmp = context.contentResolver.loadThumbnail(ContentUris.withAppendedId(base, id), Size(320, 320), null)
                    val out = ByteArrayOutputStream()
                    bmp.compress(Bitmap.CompressFormat.JPEG, 80, out)
                    sendBytes(s, "image/jpeg", out.toByteArray())
                }
                "/browse/file" -> {
                    val id = q["id"]?.toLongOrNull() ?: return respond(s, 400, JSONObject().put("error", "bad id"))
                    val uri = ContentUris.withAppendedId(base, id)
                    var fname = "file"
                    var mime = "application/octet-stream"
                    context.contentResolver.query(uri, arrayOf(MediaStore.MediaColumns.DISPLAY_NAME, MediaStore.MediaColumns.MIME_TYPE), null, null, null)?.use { c ->
                        if (c.moveToFirst()) { fname = c.getString(0) ?: fname; mime = c.getString(1) ?: mime }
                    }
                    val size = context.contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize } ?: -1L
                    val disp = if (q["dl"] == "1") "attachment" else "inline"
                    val safe = fname.replace(Regex("[^A-Za-z0-9._ -]"), "_")
                    val head = StringBuilder("HTTP/1.1 200 OK\r\nContent-Type: $mime\r\n")
                    if (size >= 0) head.append("Content-Length: $size\r\n")
                    head.append("Content-Disposition: $disp; filename=\"$safe\"; filename*=UTF-8''${URLEncoder.encode(fname, "UTF-8").replace("+", "%20")}\r\n")
                    head.append("Connection: close\r\n\r\n")
                    val os = s.getOutputStream()
                    os.write(head.toString().toByteArray())
                    context.contentResolver.openInputStream(uri)!!.use { it.copyTo(os, BUF) }
                    os.flush()
                }
                else -> respond(s, 404, JSONObject().put("error", "not found"))
            }
        } catch (e: SecurityException) {
            respond(s, 403, JSONObject().put("error", "The phone hasn't given LanShare permission to read photos and videos. Turn the browse switch off and on again on the phone and tap Allow."))
        } catch (e: Exception) {
            runCatching { respond(s, 500, JSONObject().put("error", e.message ?: "error")) }
        }
    }

    private fun sendBytes(s: Socket, type: String, bytes: ByteArray) {
        val head = "HTTP/1.1 200 OK\r\nContent-Type: $type\r\nContent-Length: ${bytes.size}\r\nConnection: close\r\n\r\n"
        s.getOutputStream().apply { write(head.toByteArray()); write(bytes); flush() }
    }

    // ------------------------------------------------------------------ sending
    /** The device that was selected when a chooser (photos, files, folder) was opened. It can drop off the list
     *  while the user is choosing, and must not silently become nobody, or somebody else. */
    private var choosingFor: Peer? = null
    fun startChoosing() { choosingFor = selectedPeer?.let { peers[it] } }
    private fun chosenPeer(): Peer? = choosingFor?.let { peers[it.id] ?: it } ?: selectedPeer?.let { peers[it] }

    /** Files were picked: ask "Send N files to X?" first (see confirmSend). */
    fun send(uris: List<Uri>) {
        val peer = chosenPeer() ?: return
        // Keep read access to documents picked with "Files" so they can be opened from history later.
        uris.forEach { runCatching { context.contentResolver.takePersistableUriPermission(it, android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION) } }
        val info = uris.map { describe(it) }
        pendingSend = PendingSend(uris, peer, info.map { it.first }, info.sumOf { maxOf(it.second, 0L) })
    }

    /** A folder was picked (Android's folder chooser): list every file in it, then ask "Send N files to X?". */
    fun sendFolder(tree: Uri) {
        val peer = chosenPeer() ?: return
        runCatching { context.contentResolver.takePersistableUriPermission(tree, android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION) }
        scanning = true
        Thread {
            val found = runCatching { listFolder(tree) }.getOrNull()
            ui {
                scanning = false
                when {
                    found == null -> folderError = "Couldn't read that folder."
                    found.second.isEmpty() -> folderError = "\"${found.first}\" has no files to send."
                    else -> pendingSend = PendingSend(found.second.map { it.first }, peer, found.second.map { it.second },
                        found.second.sumOf { maxOf(it.third, 0L) }, folder = found.first, sizes = found.second.map { it.third })
                }
            }
        }.start()
    }

    /** true while a picked folder is being listed (big folders take a moment). */
    var scanning by mutableStateOf(false)
        private set
    /** Shown once when a picked folder can't be sent; cleared by the screen. */
    var folderError by mutableStateOf<String?>(null)

    /** Folder name and every file below it as (uri, "Folder/sub/name", size), sorted by path. */
    private fun listFolder(tree: Uri): Pair<String, List<Triple<Uri, String, Long>>> {
        val rootId = DocumentsContract.getTreeDocumentId(tree)
        var top = "Folder"
        context.contentResolver.query(DocumentsContract.buildDocumentUriUsingTree(tree, rootId),
            arrayOf(DocumentsContract.Document.COLUMN_DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) top = c.getString(0)?.ifBlank { null } ?: top
        }
        top = top.replace('/', '_')
        val out = mutableListOf<Triple<Uri, String, Long>>()
        val cols = arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME,
            DocumentsContract.Document.COLUMN_MIME_TYPE, DocumentsContract.Document.COLUMN_SIZE)
        val todo = ArrayDeque(listOf(rootId to top))
        var dirs = 0
        while (todo.isNotEmpty() && dirs++ < 5000) {
            val (docId, path) = todo.removeFirst()
            context.contentResolver.query(DocumentsContract.buildChildDocumentsUriUsingTree(tree, docId), cols, null, null, null)?.use { c ->
                while (c.moveToNext()) {
                    val id = c.getString(0) ?: continue
                    val n = (c.getString(1) ?: continue).replace('/', '_')
                    if (n == "." || n == "..") continue
                    if (c.getString(2) == DocumentsContract.Document.MIME_TYPE_DIR) todo.add(id to "$path/$n")
                    else out.add(Triple(DocumentsContract.buildDocumentUriUsingTree(tree, id), "$path/$n", if (c.isNull(3)) -1L else c.getLong(3)))
                }
            }
        }
        return top to out.sortedBy { it.second.lowercase() }
    }

    fun cancelSend() { pendingSend = null }

    fun confirmSend() {
        val p = pendingSend ?: return
        pendingSend = null
        val peer = peers[p.peer.id] ?: p.peer
        // Files of one folder share a batch id, so the receiver puts them all in one folder ("Trip" or "Trip (1)").
        val batch = if (p.folder != null) UUID.randomUUID().toString().replace("-", "").take(12) else ""
        val jobs = p.uris.mapIndexed { i, uri ->
            val (fname, size) = if (p.folder != null) p.names[i] to (p.sizes?.getOrNull(i) ?: -1L) else describe(uri)
            val key = UUID.randomUUID().toString()
            transfers.add(0, Transfer(key, fname, peer.name, false, 0, size, System.currentTimeMillis(), Transfer.Status.WAITING,
                uri = uri.toString(), note = "waiting for ${peer.name} to accept"))
            Triple(key, uri, fname to size)
        }
        sender.execute {
            val refused = offer(peer, jobs.map { it.third })
            for ((key, uri, fs) in jobs) {
                if (refused != null) update(key) { it.copy(status = Transfer.Status.FAILED, error = refused, note = null) }
                else { update(key) { it.copy(note = null) }; sendOne(key, uri, fs.first, fs.second, peer, batch) }
            }
        }
    }

    /** Ask the receiver to accept these files. null = go ahead, otherwise the reason it won't take them. */
    private fun offer(peer: Peer, files: List<Pair<String, Long>>): String? = try {
        val body = JSONObject().put("files", JSONArray().apply {
            files.forEach { (n, sz) -> put(JSONObject().put("name", n).put("size", sz)) }
        }).toString().toByteArray()
        val c = URL("http://${peer.ip}:${peer.port}/offer?from=" + URLEncoder.encode(name, "UTF-8") + "&id=" + id).openConnection() as HttpURLConnection
        c.requestMethod = "POST"
        c.doOutput = true
        c.connectTimeout = 5000
        c.readTimeout = (OFFER_WAIT_MS + 15_000).toInt()
        c.setFixedLengthStreamingMode(body.size)
        c.setRequestProperty("Content-Type", "application/json")
        c.setRequestProperty("X-LanShare-Key", sendKey(peer.id))
        c.outputStream.use { it.write(body) }
        val code = c.responseCode
        val text = runCatching { (if (code == 200) c.inputStream else c.errorStream).bufferedReader().readText() }.getOrDefault("")
        c.disconnect()
        val error = runCatching { JSONObject(text).optString("error") }.getOrNull()?.ifEmpty { null }
        when {
            code == 200 -> null
            // older LanShare that doesn't ask (phone answers 404, laptop 403 "forbidden"): just send
            code == 404 || (code == 403 && error == "forbidden") -> null
            else -> error ?: "not accepted ($code)"
        }
    } catch (e: Exception) {
        "could not reach ${peer.name}: ${e.message ?: "error"}"
    }

    private fun describe(uri: Uri): Pair<String, Long> {
        var n = "file"
        var size = -1L
        context.contentResolver.query(uri, null, null, null, null)?.use { c ->
            if (c.moveToFirst()) {
                val ni = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                val si = c.getColumnIndex(OpenableColumns.SIZE)
                if (ni >= 0) n = c.getString(ni) ?: n
                if (si >= 0 && !c.isNull(si)) size = c.getLong(si)
            }
        }
        return n to size
    }

    private fun sendOne(key: String, uri: Uri, fname: String, knownSize: Long, peer: Peer, batch: String = "") {
        var temp: File? = null
        try {
            // Don't trust the size the gallery reports: after editing a photo (e.g. Samsung's editor)
            // the media database keeps the old size. Ask the real file for its length instead.
            var size = runCatching {
                context.contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize } ?: -1L
            }.getOrDefault(-1L)
            var source: () -> InputStream = { context.contentResolver.openInputStream(uri)!! }
            if (size < 0) { // still unknown: copy to cache first, the protocol needs Content-Length
                val t = File.createTempFile("lanshare", null, context.cacheDir)
                temp = t
                source().use { i -> t.outputStream().use { o -> i.copyTo(o) } }
                size = t.length()
                source = { t.inputStream() }
            }
            val start = System.currentTimeMillis()
            update(key) { it.copy(total = size, startedAt = start, status = Transfer.Status.RUNNING) }
            // Resumable upload (laptops 1.4+): the same tid on every attempt; after a dropped connection we ask
            // GET /partial how much arrived and continue from there. Older receivers just get the whole file again.
            val tid = UUID.randomUUID().toString().replace("-", "")
            var offset = 0L
            var failure = ""
            var attempt = 0
            while (true) {
                var reachable = true
                if (attempt > 0) {
                    val text = "connection lost, will continue by itself… ($attempt of ${RETRY_SECS.size})"
                    update(key) { it.copy(note = text) }
                    Thread.sleep(RETRY_SECS[attempt - 1] * 1000L)
                    when (val had = partial(peer, tid)) {
                        null -> reachable = false
                        Long.MAX_VALUE -> { update(key) { it.copy(done = size, status = Transfer.Status.DONE, note = null) }; return }
                        else -> offset = had.coerceIn(0, size)
                    }
                }
                if (reachable) {
                    val (code, body) = runCatching { uploadFrom(key, source, fname, size, offset, tid, peer, batch) }
                        .getOrElse { -1 to (it.message ?: "connection lost") }
                    if (code == 200) { update(key) { it.copy(done = size, status = Transfer.Status.DONE, note = null) }; return }
                    failure = runCatching { JSONObject(body).optString("error") }.getOrNull()?.ifEmpty { null } ?: body.ifEmpty { "refused ($code)" }
                    // A clear no (declined, receiving off, disk full...) is final; a broken connection is not.
                    if (code > 0 && code != 409 && !(code == 400 && failure == "incomplete")) break
                }
                if (++attempt > RETRY_SECS.size) break
            }
            val why = failure
            update(key) { it.copy(status = Transfer.Status.FAILED, note = null, error = why) }
        } catch (e: Exception) {
            update(key) { it.copy(status = Transfer.Status.FAILED, error = e.message ?: "failed") }
        } finally {
            temp?.delete()
        }
    }

    /** One PUT of the file from [offset]. Returns (HTTP code, body); throws if the connection breaks. */
    private fun uploadFrom(key: String, source: () -> InputStream, fname: String, size: Long, offset: Long,
                           tid: String, peer: Peer, batch: String = ""): Pair<Int, String> {
        val qs = (listOf("name" to fname, "from" to name, "id" to id, "tid" to tid,
            "total" to size.toString(), "offset" to offset.toString()) + (if (batch.isEmpty()) emptyList() else listOf("batch" to batch)))
            .joinToString("&") { (k, v) -> k + "=" + URLEncoder.encode(v, "UTF-8") }
        val c = URL("http://${peer.ip}:${peer.port}/upload?$qs").openConnection() as HttpURLConnection
        c.requestMethod = "PUT"
        c.doOutput = true
        c.connectTimeout = 5000
        c.readTimeout = 120_000
        c.setFixedLengthStreamingMode(size - offset)
        c.setRequestProperty("Content-Type", "application/octet-stream")
        c.setRequestProperty("X-LanShare-Key", sendKey(peer.id))
        var sent = offset
        var lastUi = 0L
        try {
            source().use { input ->
                var skip = offset
                while (skip > 0) { val k = input.skip(skip); if (k <= 0) break; skip -= k }
                c.outputStream.use { out ->
                    val buf = ByteArray(BUF)
                    while (sent < size) {
                        val n = input.read(buf, 0, minOf(buf.size.toLong(), size - sent).toInt())
                        if (n < 0) break
                        out.write(buf, 0, n)
                        sent += n
                        val now = System.currentTimeMillis()
                        if (now - lastUi > 200) { lastUi = now; val s = sent; update(key) { it.copy(done = s, note = null) } }
                    }
                }
            }
            val code = c.responseCode
            val body = runCatching { (if (code == 200) c.inputStream else c.errorStream).bufferedReader().readText() }.getOrDefault("")
            return code to body
        } finally {
            c.disconnect()
        }
    }

    /** How much of transfer [tid] the receiver already has: bytes, Long.MAX_VALUE if it finished, null if not reachable. */
    private fun partial(peer: Peer, tid: String): Long? = runCatching {
        val c = URL("http://${peer.ip}:${peer.port}/partial?tid=$tid").openConnection() as HttpURLConnection
        c.connectTimeout = 5000
        c.readTimeout = 10_000
        try {
            if (c.responseCode != 200) return 0L                 // older LanShare: start again
            val o = JSONObject(c.inputStream.bufferedReader().readText())
            if (o.optBoolean("done")) Long.MAX_VALUE else o.optLong("got", 0L)
        } finally { c.disconnect() }
    }.getOrNull()

    private fun update(key: String, change: (Transfer) -> Transfer) = ui {
        val i = transfers.indexOfFirst { it.key == key }
        if (i >= 0) {
            val t = change(transfers[i])
            transfers[i] = t
            if (t.status == Transfer.Status.DONE || t.status == Transfer.Status.FAILED) saveHistory()
        }
    }

    // ------------------------------------------------------------------ history
    /**
     * Take finished transfers off the list. Received files are also deleted from the phone; sent ones are
     * the originals and are never touched. [done] gets how many files were deleted and how many could not be.
     */
    fun deleteTransfers(keys: Set<String>, done: (deleted: Int, failed: Int) -> Unit) {
        val rows = transfers.filter { it.key in keys && !it.active }
        thread(isDaemon = true) {
            var deleted = 0
            var failed = 0
            for (t in rows) {
                if (!t.incoming || t.text != null || t.uri == null || t.status != Transfer.Status.DONE) continue
                val ok = runCatching { context.contentResolver.delete(Uri.parse(t.uri), null, null) >= 0 }.getOrDefault(false)
                if (ok) deleted++ else failed++
            }
            ui {
                val gone = rows.map { it.key }.toSet()
                transfers.removeAll { it.key in gone }
                saveHistory()
                done(deleted, failed)
            }
        }
    }

    /** A received file was opened: no more "New" on it. */
    fun markOpened(t: Transfer) {
        if (t.opened) return
        val i = transfers.indexOfFirst { it.key == t.key }
        if (i >= 0) { transfers[i] = transfers[i].copy(opened = true); saveHistory() }
    }

    /** Remove every finished or failed transfer from the list and from storage. */
    fun clearHistory() {
        transfers.removeAll { it.status == Transfer.Status.DONE || it.status == Transfer.Status.FAILED }
        saveHistory()
    }

    private fun saveHistory() {
        val arr = JSONArray()
        transfers.filter { it.status == Transfer.Status.DONE || it.status == Transfer.Status.FAILED }
            .take(500)
            .forEach { t ->
                arr.put(JSONObject().put("key", t.key).put("name", t.name).put("other", t.other)
                    .put("incoming", t.incoming).put("done", t.done).put("total", t.total)
                    .put("startedAt", t.startedAt).put("status", t.status.name).put("error", t.error ?: "").put("uri", t.uri ?: "")
                    .apply { t.text?.let { put("text", it) }; t.peerId?.let { put("peer", it) }; if (!t.opened) put("opened", false) })
            }
        val text = arr.toString()
        thread(isDaemon = true) {
            runCatching {
                val tmp = File(historyFile.path + ".tmp")
                tmp.writeText(text)
                tmp.renameTo(historyFile)
            }
        }
    }

    private fun loadHistory() {
        val arr = runCatching { JSONArray(historyFile.readText()) }.getOrNull() ?: return
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            transfers.add(Transfer(
                key = o.optString("key", UUID.randomUUID().toString()),
                name = o.optString("name"),
                other = o.optString("other"),
                incoming = o.optBoolean("incoming"),
                done = o.optLong("done"),
                total = o.optLong("total"),
                startedAt = o.optLong("startedAt"),
                status = runCatching { Transfer.Status.valueOf(o.optString("status")) }.getOrDefault(Transfer.Status.FAILED),
                error = o.optString("error").ifEmpty { null },
                uri = o.optString("uri").ifEmpty { null },
                text = if (o.has("text")) o.optString("text") else null,
                peerId = o.optString("peer").ifEmpty { null },
                opened = o.optBoolean("opened", true),
            ))
        }
    }

    // ------------------------------------------------------------------ helpers
    /** MIME type of a finished transfer's file, e.g. "image/jpeg", "video/mp4", "application/vnd.android.package-archive". */
    fun mimeOf(t: Transfer): String {
        val fromResolver = t.uri?.let { runCatching { context.contentResolver.getType(Uri.parse(it)) }.getOrNull() }
        if (!fromResolver.isNullOrBlank() && fromResolver != "application/octet-stream") return fromResolver
        val ext = t.name.substringAfterLast('.', "").lowercase()
        return android.webkit.MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)
            ?: if (ext == "apk") "application/vnd.android.package-archive" else (fromResolver ?: "*/*")
    }

    private fun deviceName(): String {
        val n = runCatching { Settings.Global.getString(context.contentResolver, Settings.Global.DEVICE_NAME) }.getOrNull()
        return if (!n.isNullOrBlank()) n else "${Build.MANUFACTURER} ${Build.MODEL}"
    }

    /** "Trip/day 1/a.jpg" -> [Trip, day 1, a.jpg]; drops "..", empty parts and characters Windows/Android dislike. */
    private fun safeParts(raw: String): List<String> {
        val parts = raw.replace('\\', '/').split('/')
            .map { p -> p.filter { it.code >= 32 && it !in "<>:\"|?*" }.trim().trim('.').trim().take(120) }
            .filter { it.isNotEmpty() }
            .takeLast(12)
        return parts.ifEmpty { listOf("file") }
    }

    private val batchDirs = mutableMapOf<Triple<String, String, String>, String>()

    /** "Trip", or "Trip (1)", "Trip (2)"… if Download/LanShare/Trip already has files. */
    private fun freeFolderName(name: String): String {
        var candidate = name
        var n = 1
        while (folderInUse("Download/LanShare/$candidate/")) candidate = "$name (${n++})"
        return candidate
    }

    private fun folderInUse(relPath: String): Boolean = runCatching {
        context.contentResolver.query(MediaStore.Downloads.EXTERNAL_CONTENT_URI, arrayOf(MediaStore.MediaColumns._ID),
            "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ?", arrayOf("$relPath%"), null)?.use { it.count > 0 } ?: false
    }.getOrDefault(false)
}

fun humanSize(n: Double): String {
    val units = listOf("B", "KB", "MB", "GB", "TB")
    var v = n
    var i = 0
    while (v >= 1024 && i < units.size - 1) { v /= 1024; i++ }
    return if (i == 0) "${v.toLong()} B" else String.format("%.1f %s", v, units[i])
}
