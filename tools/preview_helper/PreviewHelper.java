package phone_photo_cleaner;

import android.content.ContentResolver;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Matrix;
import android.media.ExifInterface;
import android.net.Uri;
import android.os.Looper;
import android.util.Size;
import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.FileReader;
import java.lang.reflect.Method;

/** Write scoring-sized JPEG previews on the phone. */
public final class PreviewHelper {
    private PreviewHelper() {}

    public static void main(String[] args) throws Exception {
        if (args.length != 3) {
            throw new IllegalArgumentException("usage: PreviewHelper <list-file> <out-dir> <max-side>");
        }
        int maxSide = Integer.parseInt(args[2]);
        File outDir = new File(args[1]);
        if (!outDir.exists() && !outDir.mkdirs()) {
            throw new IllegalStateException("cannot create " + outDir);
        }
        if (Looper.getMainLooper() == null) {
            Looper.prepareMainLooper();
        }
        Class<?> activityThread = Class.forName("android.app.ActivityThread");
        Method systemMain = activityThread.getMethod("systemMain");
        Object thread = systemMain.invoke(null);
        Method getSystemContext = activityThread.getMethod("getSystemContext");
        Context context = (Context) getSystemContext.invoke(thread);
        ContentResolver resolver = context.getContentResolver();

        try (BufferedReader reader = new BufferedReader(new FileReader(args[0]))) {
            String line;
            while ((line = reader.readLine()) != null) {
                String[] parts = line.split("\t", 3);
                if (parts.length != 3) {
                    continue;
                }
                String mediaId = parts[0].trim();
                String path = parts[1].trim();
                String outName = parts[2].trim();
                File out = new File(outDir, outName);
                try {
                    Bitmap bitmap = decode(resolver, mediaId, path, maxSide);
                    if (bitmap == null) {
                        System.out.println(outName + " fail");
                        System.out.flush();
                        continue;
                    }
                    Bitmap scaled = scale(bitmap, maxSide);
                    if (scaled != bitmap) {
                        bitmap.recycle();
                    }
                    try (FileOutputStream stream = new FileOutputStream(out)) {
                        scaled.compress(Bitmap.CompressFormat.JPEG, 85, stream);
                    }
                    scaled.recycle();
                    System.out.println(outName + " ok");
                    System.out.flush();
                } catch (Exception exc) {
                    System.out.println(outName + " fail");
                    System.out.flush();
                }
            }
        }
    }

    private static Bitmap decode(ContentResolver resolver, String mediaId, String path, int maxSide) {
        if (isDigits(mediaId)) {
            try {
                Uri uri = Uri.parse("content://media/external/file/" + mediaId);
                Bitmap thumb = resolver.loadThumbnail(uri, new Size(maxSide, maxSide), null);
                if (thumb != null) {
                    return thumb;
                }
            } catch (Exception ignored) {
                // Fall through to a direct file decode.
            }
        }
        return decodeFile(path, maxSide);
    }

    private static Bitmap decodeFile(String path, int maxSide) {
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(path, bounds);
        int longest = Math.max(bounds.outWidth, bounds.outHeight);
        int sample = 1;
        while (longest / (sample * 2) >= maxSide) {
            sample *= 2;
        }
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inSampleSize = sample;
        Bitmap bitmap = BitmapFactory.decodeFile(path, options);
        if (bitmap == null) {
            return null;
        }
        return rotate(bitmap, path);
    }

    private static Bitmap rotate(Bitmap bitmap, String path) {
        int degrees = 0;
        try {
            ExifInterface exif = new ExifInterface(path);
            int orientation = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            if (orientation == ExifInterface.ORIENTATION_ROTATE_90) {
                degrees = 90;
            } else if (orientation == ExifInterface.ORIENTATION_ROTATE_180) {
                degrees = 180;
            } else if (orientation == ExifInterface.ORIENTATION_ROTATE_270) {
                degrees = 270;
            }
        } catch (Exception ignored) {
            return bitmap;
        }
        if (degrees == 0) {
            return bitmap;
        }
        Matrix matrix = new Matrix();
        matrix.postRotate(degrees);
        Bitmap rotated = Bitmap.createBitmap(bitmap, 0, 0, bitmap.getWidth(), bitmap.getHeight(), matrix, true);
        if (rotated != bitmap) {
            bitmap.recycle();
        }
        return rotated;
    }

    private static Bitmap scale(Bitmap bitmap, int maxSide) {
        int longest = Math.max(bitmap.getWidth(), bitmap.getHeight());
        if (longest <= maxSide) {
            return bitmap;
        }
        float scale = maxSide / (float) longest;
        int width = Math.max(1, Math.round(bitmap.getWidth() * scale));
        int height = Math.max(1, Math.round(bitmap.getHeight() * scale));
        return Bitmap.createScaledBitmap(bitmap, width, height, true);
    }

    private static boolean isDigits(String value) {
        if (value == null || value.isEmpty()) {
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
