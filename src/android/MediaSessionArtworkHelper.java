import android.content.ComponentName;
import android.graphics.Bitmap;
import android.media.MediaMetadata;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.os.IBinder;
import android.os.Looper;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.text.Normalizer;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Minimal on-demand helper executed via Android's {@code app_process} (UID 2000 shell)
 * to query active Apple Music MediaSession metadata/artwork (user 0, exact session tag)
 * and dispatch targeted seekTo() commands without installing an APK, running a background
 * Android service, or requiring root.
 *
 * Protocol (strictly via bounded stdin; no track identifiers or metadata in argv):
 *   Command:
 *     MediaSessionArtworkHelper --stdin
 *   Stdin:
 *     Single ASCII line terminated by '\n' (<= 8192 bytes) containing space-delimited
 *     key=value tokens:
 *       v=1 mode=(artwork|meta|seek) pkg=com.apple.android.music tag=<b64url>
 *     For mode=seek additionally:
 *       pos=<ms> title=<b64url> [media_id=<b64url>] [artist=<b64url>] [album=<b64url>]
 *   Stdout:
 *     Line 1: single UTF-8 JSON object terminated by '\n' (<= 8192 bytes).
 *     Body (only for mode=artwork when status == "ok"): exact {@code size} JPEG/PNG bytes.
 */
public final class MediaSessionArtworkHelper {
    private static final String ALLOWED_PACKAGE = "com.apple.android.music";
    private static final String CALLING_PACKAGE = "com.android.shell";
    private static final int TARGET_USER_ID = 0;
    private static final int MAX_BITMAP_DIMENSION = 4096;
    private static final int MAX_IMAGE_BYTES = 4 * 1024 * 1024;
    private static final int MAX_HEADER_BYTES = 8192;
    private static final int MAX_STDIN_BYTES = 8192;
    private static final int MAX_FIELD_CHARS = 512;
    private static final int MAX_MEDIA_ID_CHARS = 512;
    private static final int MAX_TAG_CHARS = 512;
    private static final int MAX_B64_CHARS = 2732;
    private static final int JPEG_QUALITY = 90;

    private MediaSessionArtworkHelper() {}

    public static void main(String[] args) {
        try {
            run(args);
        } catch (ApiIncompatibleException e) {
            writeStatusOnly("api_incompatible");
        } catch (SecurityException e) {
            writeStatusOnly("api_incompatible");
        } catch (Throwable t) {
            writeStatusOnly("error");
        }
        System.exit(0);
    }

    private static void run(String[] args) throws Exception {
        if (args == null || args.length != 1 || !"--stdin".equals(args[0])) {
            writeStatusOnly("invalid_args");
            return;
        }
        ParseResult parsed = parseStdinRequest(System.in);
        if (parsed.request == null) {
            writeStatusOnly(parsed.errorStatus);
            return;
        }
        Request req = parsed.request;
        if ("artwork".equals(req.mode)) {
            runArtwork(req);
        } else if ("meta".equals(req.mode)) {
            runMeta(req);
        } else if ("seek".equals(req.mode)) {
            runSeek(req);
        } else {
            writeStatusOnly("invalid_args");
        }
    }

    static ParseResult parseStdinRequest(InputStream in) {
        if (in == null) {
            return ParseResult.error("invalid_args");
        }
        ByteArrayOutputStream buf = new ByteArrayOutputStream(256);
        boolean sawNewline = false;
        try {
            while (buf.size() < MAX_STDIN_BYTES) {
                int b = in.read();
                if (b < 0) {
                    break;
                }
                if (b == '\n') {
                    sawNewline = true;
                    break;
                }
                if (b < 0x20 || b > 0x7E) {
                    return ParseResult.error("invalid_args");
                }
                buf.write(b);
            }
        } catch (IOException e) {
            return ParseResult.error("invalid_args");
        }

        if (!sawNewline || buf.size() == 0) {
            return ParseResult.error("invalid_args");
        }

        String line = new String(buf.toByteArray(), StandardCharsets.US_ASCII);
        String[] tokens = line.split(" ", -1);
        Map<String, String> params = new HashMap<>();
        for (String token : tokens) {
            if (token.isEmpty()) {
                return ParseResult.error("invalid_args");
            }
            int eq = token.indexOf('=');
            if (eq <= 0) {
                return ParseResult.error("invalid_args");
            }
            String key = token.substring(0, eq);
            String val = token.substring(eq + 1);
            if (params.containsKey(key)) {
                return ParseResult.error("invalid_args");
            }
            params.put(key, val);
        }

        if (!"1".equals(params.get("v"))) {
            return ParseResult.error("invalid_args");
        }
        String mode = params.get("mode");
        if (!"artwork".equals(mode) && !"meta".equals(mode) && !"seek".equals(mode)) {
            return ParseResult.error("invalid_args");
        }
        String targetPackage = params.get("pkg");
        if (!ALLOWED_PACKAGE.equals(targetPackage)) {
            return ParseResult.error("invalid_package");
        }

        String rawTagB64 = params.get("tag");
        if (rawTagB64 == null || rawTagB64.isEmpty()) {
            return ParseResult.error("session_mismatch");
        }
        String expectedTag = decodeExactBase64Field(rawTagB64, MAX_TAG_CHARS, false);
        if (expectedTag == null || expectedTag.isEmpty() || containsControlChars(expectedTag)) {
            return ParseResult.error("invalid_args");
        }

        long posMs = -1L;
        String expectedMediaId = "";
        String expectedTitle = "";
        String expectedArtist = "";
        String expectedAlbum = "";

        if ("seek".equals(mode)) {
            for (String key : params.keySet()) {
                if (!"v".equals(key)
                        && !"mode".equals(key)
                        && !"pkg".equals(key)
                        && !"tag".equals(key)
                        && !"pos".equals(key)
                        && !"media_id".equals(key)
                        && !"title".equals(key)
                        && !"artist".equals(key)
                        && !"album".equals(key)) {
                    return ParseResult.error("invalid_args");
                }
            }
            String rawPos = params.get("pos");
            if (rawPos == null || rawPos.isEmpty()) {
                return ParseResult.error("invalid_args");
            }
            try {
                posMs = Long.parseLong(rawPos);
            } catch (NumberFormatException e) {
                return ParseResult.error("invalid_args");
            }
            if (posMs < 0L) {
                return ParseResult.error("invalid_args");
            }

            if (params.containsKey("media_id")) {
                expectedMediaId = decodeExactBase64Field(params.get("media_id"), MAX_MEDIA_ID_CHARS, true);
                if (expectedMediaId == null) {
                    return ParseResult.error("invalid_args");
                }
            }
            if (params.containsKey("title")) {
                expectedTitle = decodeExactBase64Field(params.get("title"), MAX_FIELD_CHARS, true);
                if (expectedTitle == null) {
                    return ParseResult.error("invalid_args");
                }
            }
            if (params.containsKey("artist")) {
                expectedArtist = decodeExactBase64Field(params.get("artist"), MAX_FIELD_CHARS, true);
                if (expectedArtist == null) {
                    return ParseResult.error("invalid_args");
                }
            }
            if (params.containsKey("album")) {
                expectedAlbum = decodeExactBase64Field(params.get("album"), MAX_FIELD_CHARS, true);
                if (expectedAlbum == null) {
                    return ParseResult.error("invalid_args");
                }
            }
            if (expectedTitle.isEmpty()) {
                return ParseResult.error("invalid_args");
            }
        } else {
            for (String key : params.keySet()) {
                if (!"v".equals(key)
                        && !"mode".equals(key)
                        && !"pkg".equals(key)
                        && !"tag".equals(key)) {
                    return ParseResult.error("invalid_args");
                }
            }
        }

        return ParseResult.ok(new Request(
                mode,
                expectedTag,
                posMs,
                expectedMediaId,
                expectedTitle,
                expectedArtist,
                expectedAlbum));
    }

    private static void runArtwork(Request req) throws Exception {
        prepareLooperIfNeeded();

        SelectionResult selection = selectController(req.expectedTag);
        if (selection.controller == null) {
            writeStatusOnly(selection.errorStatus);
            return;
        }

        MediaMetadata metadata = invokeGetMetadata(selection.controller);
        if (metadata == null) {
            writeStatusOnly("no_metadata");
            return;
        }

        MetadataFields fields = extractMetadataFields(metadata);

        Bitmap bitmap = extractBitmap(metadata);
        if (bitmap == null) {
            writeJsonHeader(buildStatusWithMetaJson("no_artwork", fields));
            return;
        }

        int width = bitmap.getWidth();
        int height = bitmap.getHeight();
        if (width <= 0 || height <= 0
                || width > MAX_BITMAP_DIMENSION || height > MAX_BITMAP_DIMENSION) {
            writeJsonHeader(buildStatusWithMetaJson("invalid_bitmap", fields));
            return;
        }

        ByteArrayOutputStream baos = new ByteArrayOutputStream(32768);
        String mime = "image/jpeg";
        boolean ok = bitmap.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, baos);
        if (!ok || baos.size() == 0) {
            baos.reset();
            mime = "image/png";
            ok = bitmap.compress(Bitmap.CompressFormat.PNG, 100, baos);
        }
        if (!ok || baos.size() == 0) {
            writeJsonHeader(buildStatusWithMetaJson("encode_failed", fields));
            return;
        }

        byte[] imageBytes = baos.toByteArray();
        if (imageBytes.length > MAX_IMAGE_BYTES) {
            writeJsonHeader(buildStatusWithMetaJson("image_too_large", fields));
            return;
        }

        String header = "{"
                + "\"status\":\"ok\","
                + "\"title\":" + jsonString(fields.title) + ","
                + "\"artist\":" + jsonString(fields.artist) + ","
                + "\"album\":" + jsonString(fields.album) + ","
                + "\"media_id\":" + jsonString(fields.mediaId) + ","
                + "\"media_id_truncated\":" + (fields.mediaIdTruncated ? "true" : "false") + ","
                + "\"duration_ms\":" + fields.durationMs + ","
                + "\"width\":" + width + ","
                + "\"height\":" + height + ","
                + "\"mime\":" + jsonString(mime) + ","
                + "\"size\":" + imageBytes.length
                + "}\n";
        byte[] headerBytes = header.getBytes(StandardCharsets.UTF_8);
        if (headerBytes.length > MAX_HEADER_BYTES) {
            writeStatusOnly("header_too_large");
            return;
        }

        System.out.write(headerBytes);
        System.out.write(imageBytes);
        System.out.flush();
    }

    private static void runMeta(Request req) throws Exception {
        prepareLooperIfNeeded();

        SelectionResult selection = selectController(req.expectedTag);
        if (selection.controller == null) {
            writeStatusOnly(selection.errorStatus);
            return;
        }

        MediaMetadata metadata = invokeGetMetadata(selection.controller);
        if (metadata == null) {
            writeStatusOnly("no_metadata");
            return;
        }

        MetadataFields fields = extractMetadataFields(metadata);
        writeJsonHeader(buildStatusWithMetaJson("ok", fields));
    }

    private static void runSeek(Request req) throws Exception {
        prepareLooperIfNeeded();

        SelectionResult selection = selectController(req.expectedTag);
        if (selection.controller == null) {
            writeStatusOnly(selection.errorStatus);
            return;
        }

        writeJsonHeader(executeSeekOnController(selection.controller, req));
    }

    /**
     * Reads PlaybackState and verifies ACTION_SEEK_TO BEFORE reading MediaMetadata,
     * keeping zero intermediate Binder calls between track-identity verification and
     * seekTo(). Android's seekTo API does not offer atomic compare-and-seek, so a
     * small residual window between getMetadata() and seekTo() remains unavoidable.
     */
    static String executeSeekOnController(Object controller, Request req) throws ApiIncompatibleException {
        PlaybackState playbackState = invokeGetPlaybackState(controller);
        if (playbackState == null) {
            return "{\"status\":\"no_playback_state\"}\n";
        }
        if ((playbackState.getActions() & PlaybackState.ACTION_SEEK_TO) == 0L) {
            return "{\"status\":\"seek_unsupported\"}\n";
        }

        MediaMetadata metadata = invokeGetMetadata(controller);
        if (metadata == null) {
            return "{\"status\":\"no_metadata\"}\n";
        }

        MetadataFields fields = extractMetadataFields(metadata);
        if (!matchesExpectedTrack(
                fields,
                req.expectedMediaId,
                req.expectedTitle,
                req.expectedArtist,
                req.expectedAlbum)) {
            return buildStatusWithMetaJson("stale_track", fields);
        }

        long requestedMs = req.posMs;
        if (fields.durationMs > 0L && requestedMs > fields.durationMs) {
            requestedMs = fields.durationMs;
        }

        if (!invokeSeekTo(controller, requestedMs)) {
            return buildStatusWithMetaJson("seek_failed", fields);
        }

        return "{"
                + "\"status\":\"dispatched\","
                + "\"requested_ms\":" + requestedMs + ","
                + "\"title\":" + jsonString(fields.title) + ","
                + "\"artist\":" + jsonString(fields.artist) + ","
                + "\"album\":" + jsonString(fields.album) + ","
                + "\"media_id\":" + jsonString(fields.mediaId) + ","
                + "\"media_id_truncated\":" + (fields.mediaIdTruncated ? "true" : "false") + ","
                + "\"duration_ms\":" + fields.durationMs
                + "}\n";
    }

    private static SelectionResult selectController(String expectedTag) throws ApiIncompatibleException {
        if (expectedTag == null || expectedTag.isEmpty()) {
            return SelectionResult.error("session_mismatch");
        }
        List<MediaSession.Token> tokens = fetchActiveSessionTokens();
        if (tokens == null || tokens.isEmpty()) {
            return SelectionResult.error("no_session");
        }

        List<Object> controllers = new ArrayList<>(tokens.size());
        for (MediaSession.Token token : tokens) {
            if (token == null) {
                continue;
            }
            Object controller = getControllerBinder(token);
            if (controller != null) {
                controllers.add(controller);
            }
        }
        return selectControllerFromList(controllers, expectedTag);
    }

    static SelectionResult selectControllerFromList(List<Object> controllers, String expectedTag) {
        if (expectedTag == null || expectedTag.isEmpty()) {
            return SelectionResult.error("session_mismatch");
        }
        if (controllers == null || controllers.isEmpty()) {
            return SelectionResult.error("no_session");
        }

        List<Object> matchingControllers = new ArrayList<>();
        for (Object controller : controllers) {
            if (controller == null) {
                continue;
            }
            String pkg = invokeStringMethod(controller, "getPackageName");
            if (ALLOWED_PACKAGE.equals(pkg)) {
                matchingControllers.add(controller);
            }
        }

        if (matchingControllers.isEmpty()) {
            return SelectionResult.error("no_session");
        }

        List<Object> tagged = new ArrayList<>();
        for (Object candidate : matchingControllers) {
            String tag = invokeStringMethod(candidate, "getTag");
            if (expectedTag.equals(tag)) {
                tagged.add(candidate);
            }
        }
        if (tagged.isEmpty()) {
            return SelectionResult.error("session_mismatch");
        }
        if (tagged.size() > 1) {
            return SelectionResult.error("ambiguous_session");
        }
        return SelectionResult.ok(tagged.get(0));
    }

    static MetadataFields extractMetadataFields(MediaMetadata metadata) {
        String rawTitle = trimOrEmpty(metadata.getString(MediaMetadata.METADATA_KEY_TITLE));
        String rawArtist = trimOrEmpty(metadata.getString(MediaMetadata.METADATA_KEY_ARTIST));
        if (rawArtist.isEmpty()) {
            rawArtist = trimOrEmpty(metadata.getString(MediaMetadata.METADATA_KEY_ALBUM_ARTIST));
        }
        String rawAlbum = trimOrEmpty(metadata.getString(MediaMetadata.METADATA_KEY_ALBUM));
        String rawMediaId = trimOrEmpty(metadata.getString(MediaMetadata.METADATA_KEY_MEDIA_ID));
        boolean mediaIdTruncated = rawMediaId.length() > MAX_MEDIA_ID_CHARS;
        String exactMediaId = mediaIdTruncated ? "" : rawMediaId;
        long rawDuration = metadata.getLong(MediaMetadata.METADATA_KEY_DURATION);
        long durationMs = rawDuration > 0L ? rawDuration : 0L;
        return new MetadataFields(
                capField(rawTitle),
                capField(rawArtist),
                capField(rawAlbum),
                rawTitle,
                rawArtist,
                rawAlbum,
                exactMediaId,
                mediaIdTruncated,
                durationMs);
    }

    static boolean matchesExpectedTrack(
            MetadataFields current,
            String expectedMediaId,
            String expectedTitle,
            String expectedArtist,
            String expectedAlbum) {
        if (current == null) {
            return false;
        }
        String expId = trimOrEmpty(expectedMediaId);
        String curId = trimOrEmpty(current.mediaId);

        // 1. Expected MEDIA_ID must match an exact, non-truncated current MEDIA_ID.
        if (!expId.isEmpty()) {
            if (expId.length() > MAX_MEDIA_ID_CHARS
                    || current.mediaIdTruncated
                    || curId.isEmpty()
                    || !expId.equals(curId)) {
                return false;
            }
        }

        // 2. Title is always checked against untruncated metadata (even when MEDIA_ID matches).
        String expTitle = normalizeField(expectedTitle);
        String curTitle = normalizeField(current.rawTitle);
        if (expTitle.isEmpty() || curTitle.isEmpty() || !expTitle.equals(curTitle)) {
            return false;
        }

        // 3. Artist and album must also agree strictly (no conflicting or vanished fields).
        String expArtist = normalizeField(expectedArtist);
        String curArtist = normalizeField(current.rawArtist);
        if (!expArtist.equals(curArtist)) {
            return false;
        }

        String expAlbum = normalizeField(expectedAlbum);
        String curAlbum = normalizeField(current.rawAlbum);
        if (!expAlbum.equals(curAlbum)) {
            return false;
        }

        // 4. Require sufficient identity: either an exact non-truncated MEDIA_ID or
        // at least one secondary metadata field (artist or album) alongside title.
        boolean hasVerifiedId = !expId.isEmpty() && !current.mediaIdTruncated && expId.equals(curId);
        boolean hasSecondaryField = !expArtist.isEmpty() || !expAlbum.isEmpty();
        return hasVerifiedId || hasSecondaryField;
    }

    private static String normalizeField(String value) {
        if (value == null || value.isEmpty()) {
            return "";
        }
        String normalized = Normalizer.normalize(value, Normalizer.Form.NFKC)
                .toLowerCase(Locale.ROOT)
                .trim();
        if (normalized.isEmpty()) {
            return "";
        }
        StringBuilder sb = new StringBuilder(normalized.length());
        boolean inWhitespace = false;
        for (int i = 0; i < normalized.length(); i++) {
            char c = normalized.charAt(i);
            if (Character.isWhitespace(c)) {
                if (!inWhitespace) {
                    sb.append(' ');
                    inWhitespace = true;
                }
            } else {
                sb.append(c);
                inWhitespace = false;
            }
        }
        return sb.toString();
    }

    private static String decodeExactBase64Field(String encoded, int maxChars, boolean trimResult) {
        if (encoded == null) {
            return null;
        }
        if (encoded.isEmpty()) {
            return "";
        }
        if (encoded.length() > MAX_B64_CHARS) {
            return null;
        }
        try {
            byte[] decoded = Base64.getUrlDecoder().decode(encoded);
            String text = StandardCharsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(decoded))
                    .toString();
            String value = trimResult ? text.trim() : text;
            if (value.length() > maxChars) {
                return null;
            }
            return value;
        } catch (IllegalArgumentException | CharacterCodingException e) {
            return null;
        }
    }

    private static boolean containsControlChars(String value) {
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c < 0x20 || c == 0x7F) {
                return true;
            }
        }
        return false;
    }

    @SuppressWarnings("unchecked")
    private static List<MediaSession.Token> fetchActiveSessionTokens() throws ApiIncompatibleException {
        try {
            Class<?> smClass = Class.forName("android.os.ServiceManager");
            Method getService = smClass.getMethod("getService", String.class);
            IBinder binder = (IBinder) getService.invoke(null, "media_session");
            if (binder == null) {
                throw new ApiIncompatibleException("media_session service unavailable");
            }

            Class<?> stubClass = Class.forName("android.media.session.ISessionManager$Stub");
            Method asInterface = stubClass.getMethod("asInterface", IBinder.class);
            Object manager = asInterface.invoke(null, binder);
            if (manager == null) {
                throw new ApiIncompatibleException("ISessionManager interface unavailable");
            }

            // Strictly address user 0 sessions; do not fall back to un-scoped signatures.
            Method getSessionsTwo = findMethod(manager.getClass(), "getSessions",
                    ComponentName.class, int.class);
            if (getSessionsTwo != null) {
                return (List<MediaSession.Token>) getSessionsTwo.invoke(manager, null, TARGET_USER_ID);
            }

            throw new ApiIncompatibleException("ISessionManager.getSessions(ComponentName, int) unsupported");
        } catch (ApiIncompatibleException e) {
            throw e;
        } catch (ClassNotFoundException | NoSuchMethodException | IllegalAccessException e) {
            throw new ApiIncompatibleException(e.getClass().getSimpleName());
        } catch (java.lang.reflect.InvocationTargetException e) {
            Throwable cause = e.getCause();
            if (cause instanceof SecurityException) {
                throw (SecurityException) cause;
            }
            throw new ApiIncompatibleException("invocation_failed");
        }
    }

    private static Object getControllerBinder(MediaSession.Token token) throws ApiIncompatibleException {
        try {
            Method getBinder = token.getClass().getMethod("getBinder");
            return getBinder.invoke(token);
        } catch (NoSuchMethodException | IllegalAccessException e) {
            throw new ApiIncompatibleException("token_getBinder_unsupported");
        } catch (java.lang.reflect.InvocationTargetException e) {
            throw new ApiIncompatibleException("token_getBinder_failed");
        }
    }

    private static MediaMetadata invokeGetMetadata(Object controller) throws ApiIncompatibleException {
        try {
            Method getMetadata = controller.getClass().getMethod("getMetadata");
            Object result = getMetadata.invoke(controller);
            return (result instanceof MediaMetadata) ? (MediaMetadata) result : null;
        } catch (NoSuchMethodException | IllegalAccessException e) {
            throw new ApiIncompatibleException("controller_getMetadata_unsupported");
        } catch (java.lang.reflect.InvocationTargetException e) {
            Throwable cause = e.getCause();
            if (cause instanceof SecurityException) {
                throw (SecurityException) cause;
            }
            return null;
        }
    }

    private static PlaybackState invokeGetPlaybackState(Object controller) throws ApiIncompatibleException {
        try {
            Method getPlaybackState = controller.getClass().getMethod("getPlaybackState");
            Object result = getPlaybackState.invoke(controller);
            return (result instanceof PlaybackState) ? (PlaybackState) result : null;
        } catch (NoSuchMethodException | IllegalAccessException e) {
            throw new ApiIncompatibleException("controller_getPlaybackState_unsupported");
        } catch (java.lang.reflect.InvocationTargetException e) {
            Throwable cause = e.getCause();
            if (cause instanceof SecurityException) {
                throw (SecurityException) cause;
            }
            return null;
        }
    }

    private static boolean invokeSeekTo(Object controller, long positionMs) throws ApiIncompatibleException {
        try {
            Method seekTwo = findMethod(controller.getClass(), "seekTo", String.class, long.class);
            if (seekTwo != null) {
                seekTwo.invoke(controller, CALLING_PACKAGE, positionMs);
                return true;
            }
            Method seekOne = findMethod(controller.getClass(), "seekTo", long.class);
            if (seekOne != null) {
                seekOne.invoke(controller, positionMs);
                return true;
            }
            throw new ApiIncompatibleException("controller_seekTo_unsupported");
        } catch (ApiIncompatibleException e) {
            throw e;
        } catch (IllegalAccessException e) {
            throw new ApiIncompatibleException("controller_seekTo_inaccessible");
        } catch (java.lang.reflect.InvocationTargetException e) {
            Throwable cause = e.getCause();
            if (cause instanceof SecurityException) {
                throw (SecurityException) cause;
            }
            return false;
        }
    }

    private static String invokeStringMethod(Object target, String name) {
        try {
            Method method = target.getClass().getMethod(name);
            Object result = method.invoke(target);
            return (result instanceof String) ? (String) result : "";
        } catch (Throwable ignored) {
            return "";
        }
    }

    private static Method findMethod(Class<?> cls, String name, Class<?>... params) {
        try {
            return cls.getMethod(name, params);
        } catch (NoSuchMethodException ignored) {
            return null;
        }
    }

    private static Bitmap extractBitmap(MediaMetadata metadata) {
        Bitmap bitmap = metadata.getBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART);
        if (bitmap != null) {
            return bitmap;
        }
        bitmap = metadata.getBitmap(MediaMetadata.METADATA_KEY_ART);
        if (bitmap != null) {
            return bitmap;
        }
        return metadata.getBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON);
    }

    private static String trimOrEmpty(String value) {
        return value == null ? "" : value.trim();
    }

    private static String capField(String trimmed) {
        if (trimmed.length() > MAX_FIELD_CHARS) {
            return trimmed.substring(0, MAX_FIELD_CHARS);
        }
        return trimmed;
    }

    private static String buildStatusWithMetaJson(String status, MetadataFields fields) {
        return "{"
                + "\"status\":" + jsonString(status) + ","
                + "\"title\":" + jsonString(fields.title) + ","
                + "\"artist\":" + jsonString(fields.artist) + ","
                + "\"album\":" + jsonString(fields.album) + ","
                + "\"media_id\":" + jsonString(fields.mediaId) + ","
                + "\"media_id_truncated\":" + (fields.mediaIdTruncated ? "true" : "false") + ","
                + "\"duration_ms\":" + fields.durationMs
                + "}\n";
    }

    private static void writeStatusOnly(String status) {
        writeJsonHeader("{\"status\":" + jsonString(status) + "}\n");
    }

    private static void writeJsonHeader(String jsonLine) {
        try {
            byte[] bytes = jsonLine.getBytes(StandardCharsets.UTF_8);
            if (bytes.length > MAX_HEADER_BYTES) {
                bytes = "{\"status\":\"header_too_large\"}\n".getBytes(StandardCharsets.UTF_8);
            }
            System.out.write(bytes);
            System.out.flush();
        } catch (Throwable ignored) {
            // Best-effort stdout write on error exit.
        }
    }

    private static String jsonString(String input) {
        if (input == null) {
            return "\"\"";
        }
        StringBuilder sb = new StringBuilder(input.length() + 2);
        sb.append('"');
        for (int i = 0; i < input.length(); i++) {
            char c = input.charAt(i);
            switch (c) {
                case '"':
                    sb.append("\\\"");
                    break;
                case '\\':
                    sb.append("\\\\");
                    break;
                case '\b':
                    sb.append("\\b");
                    break;
                case '\f':
                    sb.append("\\f");
                    break;
                case '\n':
                    sb.append("\\n");
                    break;
                case '\r':
                    sb.append("\\r");
                    break;
                case '\t':
                    sb.append("\\t");
                    break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
                    break;
            }
        }
        sb.append('"');
        return sb.toString();
    }

    @SuppressWarnings("deprecation")
    private static void prepareLooperIfNeeded() {
        try {
            if (Looper.getMainLooper() == null) {
                Looper.prepareMainLooper();
            }
        } catch (Throwable ignored) {
            // Looper may already be prepared on some Android builds.
        }
    }

    static final class Request {
        final String mode;
        final String expectedTag;
        final long posMs;
        final String expectedMediaId;
        final String expectedTitle;
        final String expectedArtist;
        final String expectedAlbum;

        Request(
                String mode,
                String expectedTag,
                long posMs,
                String expectedMediaId,
                String expectedTitle,
                String expectedArtist,
                String expectedAlbum) {
            this.mode = mode;
            this.expectedTag = expectedTag;
            this.posMs = posMs;
            this.expectedMediaId = expectedMediaId;
            this.expectedTitle = expectedTitle;
            this.expectedArtist = expectedArtist;
            this.expectedAlbum = expectedAlbum;
        }
    }

    static final class ParseResult {
        final Request request;
        final String errorStatus;

        private ParseResult(Request request, String errorStatus) {
            this.request = request;
            this.errorStatus = errorStatus;
        }

        static ParseResult ok(Request request) {
            return new ParseResult(request, "");
        }

        static ParseResult error(String errorStatus) {
            return new ParseResult(null, errorStatus);
        }
    }

    static final class SelectionResult {
        final Object controller;
        final String errorStatus;

        private SelectionResult(Object controller, String errorStatus) {
            this.controller = controller;
            this.errorStatus = errorStatus;
        }

        static SelectionResult ok(Object controller) {
            return new SelectionResult(controller, "");
        }

        static SelectionResult error(String errorStatus) {
            return new SelectionResult(null, errorStatus);
        }
    }

    static final class MetadataFields {
        final String title;
        final String artist;
        final String album;
        final String rawTitle;
        final String rawArtist;
        final String rawAlbum;
        final String mediaId;
        final boolean mediaIdTruncated;
        final long durationMs;

        MetadataFields(
                String title,
                String artist,
                String album,
                String rawTitle,
                String rawArtist,
                String rawAlbum,
                String mediaId,
                boolean mediaIdTruncated,
                long durationMs) {
            this.title = title;
            this.artist = artist;
            this.album = album;
            this.rawTitle = rawTitle;
            this.rawArtist = rawArtist;
            this.rawAlbum = rawAlbum;
            this.mediaId = mediaId;
            this.mediaIdTruncated = mediaIdTruncated;
            this.durationMs = durationMs;
        }
    }

    static final class ApiIncompatibleException extends Exception {
        private static final long serialVersionUID = 1L;

        ApiIncompatibleException(String message) {
            super(message);
        }
    }
}
