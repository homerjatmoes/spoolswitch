package app.spoolswitch.tagwriter;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.Arrays;

import javax.crypto.Cipher;
import javax.crypto.spec.SecretKeySpec;

/**
 * How a Creality CFS tag is locked and encrypted. The method is documented by the community
 * (github.com/DnG-Crafts/K2-RFID): sector 1 holds 48 AES-encrypted characters behind a key worked out from the tag's
 * own serial number, sector 2 holds 48 plain ones. No Android classes here, so it can be checked on a computer.
 */
final class CrealityTag {
    static final int SECTOR_BYTES = 48;
    private static final byte[] LOCK_KEY = "q3bu^t1nqfZ(pf$1".getBytes(StandardCharsets.US_ASCII);
    private static final byte[] DATA_KEY = "H@CFkRnz@KAtBJp2".getBytes(StandardCharsets.US_ASCII);

    private CrealityTag() {
    }

    /** The sector 1 key of the tag with this serial number, or null if it isn't the usual 4 bytes. */
    static byte[] sectorKey(byte[] uid) throws GeneralSecurityException {
        if (uid == null || uid.length != 4) {
            return null;
        }
        byte[] block = new byte[16];
        for (int i = 0; i < block.length; i++) {
            block[i] = uid[i % 4];
        }
        return Arrays.copyOf(aes(Cipher.ENCRYPT_MODE, LOCK_KEY, block), 6);
    }

    static byte[] encrypt(byte[] plain) throws GeneralSecurityException {
        return aes(Cipher.ENCRYPT_MODE, DATA_KEY, plain);
    }

    /** The text in sector 1, or null if it isn't a Creality tag's. */
    static String decrypt(byte[] stored) throws GeneralSecurityException {
        byte[] plain = aes(Cipher.DECRYPT_MODE, DATA_KEY, stored);
        for (byte b : plain) {
            if (b < 0x20 || b > 0x7E) {
                return null;
            }
        }
        return new String(plain, StandardCharsets.US_ASCII);
    }

    private static byte[] aes(int mode, byte[] key, byte[] data) throws GeneralSecurityException {
        Cipher c = Cipher.getInstance("AES/ECB/NoPadding");
        c.init(mode, new SecretKeySpec(key, "AES"));
        return c.doFinal(data);
    }

    /**
     * The sector trailer with both keys replaced and the access bits kept, or null if those bits aren't a valid set:
     * writing a bad set would lock the sector for good.
     */
    static byte[] trailer(byte[] current, byte[] key) {
        if (current == null || current.length != 16 || key == null || key.length != 6) {
            return null;
        }
        int b6 = current[6] & 0xFF, b7 = current[7] & 0xFF, b8 = current[8] & 0xFF;
        boolean valid = (b6 & 0x0F) == (~(b7 >> 4) & 0x0F)        // each group is stored twice, once inverted
                && (b6 >> 4) == (~b8 & 0x0F)
                && (b7 & 0x0F) == (~(b8 >> 4) & 0x0F);
        if (!valid) {
            return null;
        }
        byte[] out = current.clone();
        System.arraycopy(key, 0, out, 0, 6);
        System.arraycopy(key, 0, out, 10, 6);
        return out;
    }
}
