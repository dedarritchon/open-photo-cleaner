package phone_photo_cleaner;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.net.Uri;
import android.os.Looper;
import java.io.BufferedReader;
import java.io.FileReader;
import java.lang.reflect.Method;

/** Trash or permanently delete MediaStore rows from one shell process. */
public final class TrashHelper {
    private TrashHelper() {}

    public static void main(String[] args) throws Exception {
        if (args.length < 1 || args.length > 2) {
            throw new IllegalArgumentException("usage: TrashHelper <id-file> [trash|delete]");
        }
        boolean permanent = args.length == 2 && "delete".equals(args[1]);
        if (Looper.getMainLooper() == null) {
            Looper.prepareMainLooper();
        }
        Class<?> activityThread = Class.forName("android.app.ActivityThread");
        Method systemMain = activityThread.getMethod("systemMain");
        Object thread = systemMain.invoke(null);
        Method getSystemContext = activityThread.getMethod("getSystemContext");
        Context context = (Context) getSystemContext.invoke(thread);
        ContentResolver resolver = context.getContentResolver();
        ContentValues values = new ContentValues();
        values.put("is_trashed", 1);
        try (BufferedReader reader = new BufferedReader(new FileReader(args[0]))) {
            String line;
            while ((line = reader.readLine()) != null) {
                String id = line.trim();
                if (!isDigits(id)) {
                    continue;
                }
                Uri uri = Uri.parse("content://media/external/file/" + id);
                int changed = permanent
                    ? resolver.delete(uri, null, null)
                    : resolver.update(uri, values, null, null);
                System.out.println(id + " " + changed);
            }
        }
    }

    private static boolean isDigits(String value) {
        if (value.isEmpty()) {
            return false;
        }
        for (int i = 0; i < value.length(); i++) {
            if (!Character.isDigit(value.charAt(i))) {
                return false;
            }
        }
        return true;
    }
}
