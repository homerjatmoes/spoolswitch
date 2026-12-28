package app.spoolswitch.tagwriter;

import android.nfc.Tag;
import android.nfc.tech.MifareClassic;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.Arrays;

/**
 * One MIFARE Classic tag held to the phone, for the RFID page: say what it holds, write it as a QIDI or a Creality tag,
 * or bring it back to a blank tag. Only sectors 1 and 2 are touched. Sector 1's keys are changed only between the
 * factory key and the tag's own Creality key, and always checked by opening the sector again.
 */
final class TagSession implements AutoCloseable {
    /** A problem the person can act on. */
    static final class TagError extends IOException {
        TagError(String message) {
            super(message);
        }
    }

    static final byte[] KEY_QIDI = {(byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7};
    private static final int SECTOR = 1, SECOND = 2, BLOCK = 16;
    private static final int TRIES = 3;

    final byte[] uid;
    private final MifareClassic mfc;
    private final byte[] crealityKey;
    private byte[] key;                    // the key A that opened sector 1, null if none did

    /** What a tag holds: kind is blank, qidi, creality, other (unknown data) or locked (no key fits). */
    static final class Content {
        String kind;
        byte[] block;                      // qidi: the 16 bytes of block 4
        String text;                       // creality: the 48 characters of sector 1
    }

    TagSession(Tag tag) throws IOException, GeneralSecurityException {
        uid = tag.getId();
        mfc = MifareClassic.get(tag);
        if (mfc == null) {
            throw new TagError("That is not a MIFARE Classic tag.");
        }
        crealityKey = CrealityTag.sectorKey(uid);
        mfc.connect();
        key = unlock(SECTOR, MifareClassic.KEY_DEFAULT, KEY_QIDI, crealityKey);
    }

    /** The first key that opens the sector. A tag stops answering after a refused key on some phones, so reconnect then. */
    private byte[] unlock(int sector, byte[]... keys) throws IOException {
        for (byte[] k : keys) {
            if (k == null) {
                continue;
            }
            for (int i = 0; i < 2; i++) {
                try {
                    if (mfc.authenticateSectorWithKeyA(sector, k)) {
                        return k;
                    }
                    reconnect();
                    break;                 // refused: the next key
                } catch (IOException e) {
                    reconnect();           // no answer: this key once more
                }
            }
        }
        return null;
    }

    private void reconnect() throws IOException {
        try {
            mfc.close();
        } catch (IOException ignored) {
        }
        mfc.connect();
    }

    private boolean isLockedAsCreality() {
        return key != null && Arrays.equals(key, crealityKey);
    }

    Content read() throws IOException, GeneralSecurityException {
        Content c = new Content();
        if (key == null) {
            c.kind = "locked";
            return c;
        }
        byte[] data = readData(SECTOR, key);
        c.block = Arrays.copyOf(data, BLOCK);
        if (allZero(data, 0)) {
            c.kind = "blank";
        } else if (isLockedAsCreality()) {
            c.text = CrealityTag.decrypt(data);
            c.kind = c.text == null ? "other" : "creality";
        } else {
            c.kind = allZero(data, 3) ? "qidi" : "other";
        }
        return c;
    }

    void writeQidi(byte[] block) throws IOException {
        needKey();
        if (isLockedAsCreality()) {
            format();
        }
        byte[] data = Arrays.copyOf(block, CrealityTag.SECTOR_BYTES);
        writeData(SECTOR, key, data);
        check(data, readData(SECTOR, key));
    }

    /** text: 96 characters. Sector 2 goes first, so a tag lifted too early isn't left locked and half written. */
    void writeCreality(String text) throws IOException, GeneralSecurityException {
        needKey();
        if (crealityKey == null) {
            throw new TagError("This tag's serial number isn't 4 bytes long, so it can't be a Creality tag. Use another tag.");
        }
        byte[] all = text.getBytes(StandardCharsets.US_ASCII);
        writeSecond(Arrays.copyOfRange(all, CrealityTag.SECTOR_BYTES, 2 * CrealityTag.SECTOR_BYTES));
        byte[] data = CrealityTag.encrypt(Arrays.copyOf(all, CrealityTag.SECTOR_BYTES));
        key = reopen(key);
        writeData(SECTOR, key, data);
        if (!isLockedAsCreality()) {
            changeKey(crealityKey);
        }
        check(data, readData(SECTOR, key));
    }

    /** Empty sectors 1 and 2 and, on a Creality tag, put the factory key back. */
    void format() throws IOException {
        needKey();
        byte[] empty = new byte[CrealityTag.SECTOR_BYTES];
        writeData(SECTOR, key, empty);
        if (isLockedAsCreality()) {
            changeKey(MifareClassic.KEY_DEFAULT);
        }
        check(empty, readData(SECTOR, key));
        writeSecond(empty);
        key = reopen(key);
    }

    private void needKey() throws TagError {
        if (key == null) {
            throw new TagError("This tag is locked with a key the app doesn't know, so it can't be changed.");
        }
    }

    private byte[] reopen(byte[] k) throws IOException {
        for (int i = 0; i < TRIES; i++) {
            byte[] got = unlock(SECTOR, k);
            if (got != null) {
                return got;
            }
        }
        throw new IOException("the tag stopped answering");
    }

    private void changeKey(byte[] next) throws IOException {
        int block = mfc.sectorToBlock(SECTOR) + 3;
        byte[] trailer = CrealityTag.trailer(mfc.readBlock(block), next);
        if (trailer == null) {
            throw new TagError("This tag's lock settings are damaged, so its key was left alone. Use another tag.");
        }
        writeBlock(SECTOR, key, block, trailer);
        reconnect();
        key = reopen(next);
    }

    private byte[] readData(int sector, byte[] k) throws IOException {
        IOException last = null;
        for (int i = 0; i < TRIES; i++) {
            try {
                byte[] out = new byte[CrealityTag.SECTOR_BYTES];
                for (int b = 0; b < 3; b++) {
                    System.arraycopy(mfc.readBlock(mfc.sectorToBlock(sector) + b), 0, out, b * BLOCK, BLOCK);
                }
                return out;
            } catch (IOException e) {
                last = e;
                unlock(sector, k);
            }
        }
        throw last;
    }

    private void writeData(int sector, byte[] k, byte[] data) throws IOException {
        for (int b = 0; b < 3; b++) {
            writeBlock(sector, k, mfc.sectorToBlock(sector) + b, Arrays.copyOfRange(data, b * BLOCK, (b + 1) * BLOCK));
        }
    }

    /** Some tags only let key B write. Both keys are the same on every tag this app handles, so it is tried too. */
    private void writeBlock(int sector, byte[] k, int block, byte[] data) throws IOException {
        IOException last = null;
        for (int i = 0; i < TRIES; i++) {
            try {
                mfc.writeBlock(block, data);
                return;
            } catch (IOException e) {
                last = e;
                reconnect();
                boolean open = i == 0 ? mfc.authenticateSectorWithKeyB(sector, k) : mfc.authenticateSectorWithKeyA(sector, k);
                if (!open) {
                    reconnect();
                    unlock(sector, k);
                }
            }
        }
        throw last;
    }

    /** Sector 2 only names the printer, so a tag whose sector 2 has another key is used without it. */
    private void writeSecond(byte[] data) throws IOException {
        if (unlock(SECOND, MifareClassic.KEY_DEFAULT) != null) {
            writeData(SECOND, MifareClassic.KEY_DEFAULT, data);
        }
    }

    private static void check(byte[] wanted, byte[] got) throws TagError {
        if (!Arrays.equals(wanted, got)) {
            throw new TagError("Written, but reading it back gave something different. Try again.");
        }
    }

    private static boolean allZero(byte[] data, int from) {
        for (int i = from; i < data.length; i++) {
            if (data[i] != 0) {
                return false;
            }
        }
        return true;
    }

    @Override
    public void close() {
        try {
            mfc.close();
        } catch (IOException ignored) {
        }
    }
}
