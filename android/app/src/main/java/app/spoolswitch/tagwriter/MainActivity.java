package app.spoolswitch.tagwriter;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.nfc.NfcAdapter;
import android.nfc.Tag;
import android.nfc.tech.MifareClassic;
import android.os.Build;
import android.os.Bundle;
import android.os.Vibrator;
import android.text.InputType;
import android.view.Menu;
import android.view.MenuItem;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.Arrays;

/**
 * SpoolSwitch in a WebView, plus native functions for its RFID page: read, write and format the tags of a QIDI Box and
 * a Creality CFS (see TagSession). Chrome can't do this itself, because Web NFC doesn't support MIFARE Classic.
 *
 * The older Tags page still works in the app too: it only writes block 4 of sector 1, never a sector trailer.
 */
public class MainActivity extends Activity {
    private static final String PREFS = "spoolswitch";
    private static final String PREF_URL = "url";
    private static final int BLOCK_SECTOR = 1;                 // block 4 is the first block of sector 1
    private static final long WRITE_WINDOW_MS = 60_000;        // a write request waits this long for a tag
    private static final byte[] KEY_VENDOR = {(byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7};

    private WebView web;
    private NfcAdapter nfc;
    private String baseUrl;
    private volatile byte[] pending;                           // 16 bytes waiting for a tag, or null
    private volatile long pendingAt;
    private volatile boolean reading;                          // a read of block 4 is waiting for a tag
    private volatile long readingAt;
    private volatile JSONObject job;                           // what the RFID page asked for, waiting for a tag
    private volatile long jobAt;
    private volatile Tag lastTag;                              // the tag a question is about: often still at the phone

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        nfc = NfcAdapter.getDefaultAdapter(this);

        web = new WebView(this);
        setContentView(web);
        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        web.addJavascriptInterface(new Bridge(), "Android");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                Uri base = Uri.parse(baseUrl == null ? "" : baseUrl);
                if (u.getHost() != null && u.getHost().equals(base.getHost())) {
                    return false;                              // stays in the app
                }
                startActivity(new Intent(Intent.ACTION_VIEW, u));   // anything else opens in the browser
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> request.grant(request.getResources()));   // the camera, for scanning labels
            }
        });
        web.setDownloadListener((url, ua, disposition, mime, length) ->
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))));

        if (Build.VERSION.SDK_INT >= 23 && checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1);
        }

        baseUrl = getSharedPreferences(PREFS, MODE_PRIVATE).getString(PREF_URL, null);
        if (baseUrl == null) {
            askForUrl(true);
        } else {
            web.loadUrl(baseUrl + "/rfid");
        }
        if (nfc == null) {
            Toast.makeText(this, "This phone has no NFC", Toast.LENGTH_LONG).show();
        } else if (!nfc.isEnabled()) {
            Toast.makeText(this, "Turn NFC on in the phone's settings", Toast.LENGTH_LONG).show();
        }
    }

    // ---- server address ---------------------------------------------------------------------
    private void askForUrl(final boolean first) {
        final EditText box = new EditText(this);
        box.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        box.setText(baseUrl == null ? "https://" : baseUrl);
        new AlertDialog.Builder(this)
                .setTitle("SpoolSwitch address")
                .setMessage("The address you open SpoolSwitch at, for example https://spoolswitch.example.com")
                .setView(box)
                .setCancelable(!first)
                .setPositiveButton("Open", (d, w) -> {
                    String u = box.getText().toString().trim();
                    if (u.isEmpty()) {
                        return;
                    }
                    if (!u.contains("://")) {
                        u = "https://" + u;
                    }
                    while (u.endsWith("/")) {
                        u = u.substring(0, u.length() - 1);
                    }
                    baseUrl = u;
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(PREF_URL, u).apply();
                    web.loadUrl(u + "/rfid");
                })
                .show();
    }

    @Override
    public boolean onCreateOptionsMenu(Menu menu) {
        menu.add(0, 1, 0, "Change address");
        menu.add(0, 2, 1, "RFID page");
        menu.add(0, 3, 2, "Slots page");
        menu.add(0, 4, 3, "Tags page (all spools)");
        try {
            menu.add(0, 5, 4, "App version " + getPackageManager().getPackageInfo(getPackageName(), 0).versionName).setEnabled(false);
        } catch (PackageManager.NameNotFoundException e) {
            // always there: it's this app
        }
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem item) {
        if (item.getItemId() == 1) {
            askForUrl(false);
        } else if (baseUrl != null) {
            web.loadUrl(baseUrl + (item.getItemId() == 2 ? "/rfid" : item.getItemId() == 4 ? "/tags" : "/"));
        }
        return true;
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    // ---- NFC --------------------------------------------------------------------------------
    @Override
    protected void onResume() {
        super.onResume();
        if (nfc == null) {
            return;
        }
        int flags = Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0;
        PendingIntent pi = PendingIntent.getActivity(this, 0,
                new Intent(this, getClass()).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), flags);
        IntentFilter[] filters = {new IntentFilter(NfcAdapter.ACTION_TECH_DISCOVERED)};
        String[][] techs = {{MifareClassic.class.getName()}};
        nfc.enableForegroundDispatch(this, pi, filters, techs);
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (nfc != null) {
            nfc.disableForegroundDispatch(this);
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        final Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
        if (tag == null) {
            return;
        }
        final JSONObject wanted = job;
        if (wanted != null && System.currentTimeMillis() - jobAt <= WRITE_WINDOW_MS) {
            job = null;
            new Thread(() -> run(tag, wanted, false)).start();
            return;
        }
        if (reading && System.currentTimeMillis() - readingAt <= WRITE_WINDOW_MS) {
            reading = false;
            new Thread(() -> read(tag)).start();
            return;
        }
        final byte[] data = pending;
        if (data == null || System.currentTimeMillis() - pendingAt > WRITE_WINDOW_MS) {
            pending = null;
            status("info", "Tag seen, but nothing is waiting. Press Read, Write or Format first.");
            return;
        }
        new Thread(() -> write(tag, data)).start();           // NFC I/O must stay off the UI thread
    }

    // ---- the RFID page: one job at a time, answered with window.onRfid({...}) ------------------
    /**
     * job: op (read, write, format), kind (qidi, creality), data (32 hex characters, or 96 characters of text),
     * own (serial numbers of the spool's own tags), confirmed (the serial number the person said may be erased).
     * retry: the tag may have left the phone since the question was asked; then wait for it instead of failing.
     */
    private synchronized void run(Tag tag, JSONObject wanted, boolean retry) {
        String op = wanted.optString("op"), confirmed = wanted.optString("confirmed");
        JSONObject out = new JSONObject();
        TagSession session = null;
        try {
            out.put("op", op);
            try {
                session = new TagSession(tag);
            } catch (Exception e) {
                if (retry) {
                    waitFor(wanted);
                    return;
                }
                throw e;
            }
            String uid = hex(session.uid);
            out.put("uid", uid);
            TagSession.Content found = session.read();
            out.put("kind", found.kind);
            out.put("block", found.block == null ? "" : hex(found.block));
            out.put("text", found.text == null ? "" : found.text);
            if (op.equals("read")) {
                answer(out, true, "Tag read");
                return;
            }
            if (!confirmed.isEmpty() && !confirmed.equals(uid)) {
                throw new TagSession.TagError("That is a different tag, so nothing was changed.");
            }
            boolean own = op.equals("write") && contains(wanted.optJSONArray("own"), uid);
            if (!found.kind.equals("blank") && !found.kind.equals("locked") && confirmed.isEmpty() && !own) {
                lastTag = tag;
                out.put("ask", true);          // the tag holds something: the page asks before it is erased
                answer(out, true, "This tag isn't empty");
                return;
            }
            if (op.equals("format")) {
                session.format();
            } else if (wanted.optString("kind").equals("creality")) {
                session.writeCreality(wanted.getString("data"));
            } else {
                session.writeQidi(unhex(wanted.getString("data")));
            }
            out.put("done", true);
            answer(out, true, op.equals("format") ? "Tag formatted" : "Tag written");
        } catch (TagSession.TagError e) {
            fail(out, e.getMessage());
        } catch (Exception e) {
            fail(out, "The tag moved or stopped answering. Hold it steady against the back of the phone and try again.");
        } finally {
            if (session != null) {
                session.close();
            }
        }
    }

    private void waitFor(JSONObject wanted) {
        pending = null;
        reading = false;
        jobAt = System.currentTimeMillis();
        job = wanted;
    }

    private static boolean contains(JSONArray list, String uid) {
        for (int i = 0; list != null && i < list.length(); i++) {
            if (uid.equals(list.optString(i))) {
                return true;
            }
        }
        return false;
    }

    private void fail(JSONObject out, String message) {
        try {
            out.put("error", message);
        } catch (JSONException ignored) {
        }
        answer(out, false, message);
    }

    private void answer(final JSONObject out, boolean ok, String message) {
        feedback(ok, message);
        runOnUiThread(() -> web.evaluateJavascript("window.onRfid && window.onRfid(" + out + ")", null));
    }

    private static byte[] unhex(String hex) {
        byte[] b = new byte[hex.length() / 2];
        for (int i = 0; i < b.length; i++) {
            b[i] = (byte) Integer.parseInt(hex.substring(2 * i, 2 * i + 2), 16);
        }
        return b;
    }

    // ---- the Tags page ------------------------------------------------------------------------
    private void write(Tag tag, byte[] data) {
        MifareClassic mfc = MifareClassic.get(tag);
        if (mfc == null) {
            status("error", "That is not a MIFARE Classic tag.");
            return;
        }
        try {
            mfc.connect();
            boolean ok = mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, MifareClassic.KEY_DEFAULT)
                    || mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, KEY_VENDOR);
            if (!ok) {
                status("error", "The tag's keys are not the factory ones, so it was left alone.");
                return;
            }
            int block = mfc.sectorToBlock(BLOCK_SECTOR);
            mfc.writeBlock(block, data);
            byte[] back = mfc.readBlock(block);
            if (!Arrays.equals(back, data)) {
                status("error", "Written, but reading it back gave something different. Try again.");
                return;
            }
            pending = null;
            status("ok", hex(back).substring(0, 6) + " (read back from the tag)");
        } catch (Exception e) {
            status("error", "Could not write: " + e.getMessage() + ". Hold the tag steady against the back of the phone and try again.");
        } finally {
            try {
                mfc.close();
            } catch (Exception ignored) {
            }
        }
    }

    private void read(Tag tag) {
        MifareClassic mfc = MifareClassic.get(tag);
        if (mfc == null) {
            readResult(null, null, "That is not a MIFARE Classic tag.");
            return;
        }
        try {
            mfc.connect();
            boolean ok = mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, MifareClassic.KEY_DEFAULT)
                    || mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, KEY_VENDOR);
            if (!ok) {
                readResult(hex(tag.getId()), null, "The tag's keys are not the factory ones, so it can't be read here.");
                return;
            }
            byte[] block = mfc.readBlock(mfc.sectorToBlock(BLOCK_SECTOR));
            readResult(hex(tag.getId()), hex(block), "");
        } catch (Exception e) {
            readResult(null, null, "Could not read: " + e.getMessage() + ". Hold the tag steady against the back of the phone and try again.");
        } finally {
            try {
                mfc.close();
            } catch (Exception ignored) {
            }
        }
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) {
            sb.append(String.format("%02X", x));
        }
        return sb.toString();
    }

    /** Buzz and toast, so a write or read is felt even when the page is out of sight. */
    @SuppressWarnings("deprecation")
    private void feedback(final boolean ok, final String message) {
        runOnUiThread(() -> {
            Toast.makeText(this, message, Toast.LENGTH_LONG).show();
            Vibrator v = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
            if (v != null && v.hasVibrator()) {
                if (ok) {
                    v.vibrate(150);
                } else {
                    v.vibrate(new long[]{0, 120, 100, 120, 100, 120}, -1);
                }
            }
        });
    }

    /** window.onTagRead(uid, block4Hex, error): block4Hex is null if it could not be read. */
    private void readResult(final String uid, final String block, final String error) {
        feedback(block != null, block != null ? "Read " + block.substring(0, 6) : error);
        runOnUiThread(() -> web.evaluateJavascript("window.onTagRead && window.onTagRead("
                + JSONObject.quote(uid == null ? "" : uid) + ","
                + (block == null ? "null" : JSONObject.quote(block)) + ","
                + JSONObject.quote(error) + ")", null));
    }

    /** Tell the page what happened: window.onTagStatus(state, message). */
    private void status(final String state, final String message) {
        if (state.equals("ok")) {
            feedback(true, "Tag written: " + message);
        } else if (state.equals("error")) {
            feedback(false, message);
        }
        runOnUiThread(() -> web.evaluateJavascript("window.onTagStatus && window.onTagStatus("
                + JSONObject.quote(state) + "," + JSONObject.quote(message) + ")", null));
    }

    /** What the SpoolSwitch page can call as Android.xxx(). */
    private class Bridge {
        @JavascriptInterface
        public boolean canWrite() {
            return nfc != null && nfc.isEnabled();
        }

        /** hex: 32 characters, the 16 bytes for block 4. Waits for a tag to be held to the phone. */
        @JavascriptInterface
        public void writeTag(String hex) {
            if (hex == null || !hex.matches("[0-9A-Fa-f]{32}")) {
                status("error", "Not a 16-byte value.");
                return;
            }
            if (nfc == null || !nfc.isEnabled()) {
                status("error", "NFC is off. Turn it on in the phone's settings.");
                return;
            }
            byte[] b = unhex(hex);
            job = null;
            reading = false;
            pendingAt = System.currentTimeMillis();
            pending = b;
            status("waiting", "Hold the tag to the back of the phone.");
        }

        /** Waits for a tag, then calls window.onTagRead with what block 4 holds. */
        @JavascriptInterface
        public void readTag() {
            if (nfc == null || !nfc.isEnabled()) {
                status("error", "NFC is off. Turn it on in the phone's settings.");
                return;
            }
            pending = null;
            job = null;
            readingAt = System.currentTimeMillis();
            reading = true;
            status("waiting", "Hold the tag to the back of the phone.");
        }

        @JavascriptInterface
        public void cancel() {
            pending = null;
            reading = false;
            job = null;
            lastTag = null;
        }

        /** The RFID page's one call: see run(). Returns what is wrong, or "" when it waits for a tag. */
        @JavascriptInterface
        public String rfid(String json) {
            if (nfc == null || !nfc.isEnabled()) {
                return "NFC is off. Turn it on in the phone's settings.";
            }
            final JSONObject wanted;
            try {
                wanted = new JSONObject(json);
            } catch (JSONException e) {
                return "The page sent something the app doesn't understand.";
            }
            String op = wanted.optString("op"), data = wanted.optString("data");
            boolean good = op.equals("read") || op.equals("format") || op.equals("write")
                    && data.matches(wanted.optString("kind").equals("creality") ? "[ -~]{96}" : "[0-9A-Fa-f]{32}");
            if (!good) {
                return "The page sent something the app doesn't understand.";
            }
            final Tag tag = lastTag;
            lastTag = null;
            if (tag != null && hex(tag.getId()).equals(wanted.optString("confirmed"))) {
                job = null;
                new Thread(() -> run(tag, wanted, true)).start();    // still at the phone? Then no second tap is needed
            } else {
                waitFor(wanted);
            }
            return "";
        }
    }
}
