package com.cloudrvc;

import android.annotation.SuppressLint;
import android.app.Application;
import android.content.AttributionSource;
import android.content.Context;
import android.content.ContextWrapper;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.accessibilityservice.AccessibilityServiceInfo;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioRecordingConfiguration;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.AudioEffect;
import android.os.Build;
import android.os.IBinder;
import android.os.Looper;
import android.os.Process;
import android.view.accessibility.AccessibilityManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.DataInputStream;
import java.io.FileDescriptor;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.io.PrintStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * 通过系统的 AudioPolicy 为所选应用提供虚拟麦克风，由 cloud-rvcd 用 app_process 启动。
 *
 * 虚拟麦克风只播放 cloud-rvcd 发来的声音，缺帧、迟到或出错时输出静音；cloud-rvcd 退出后
 * 本进程保持静音。同时运行两个进程，前一个意外退出时系统会切换到后一个。
 *
 * 输出：M + 1920 字节         麦克风的一帧
 *       P                     请求下一帧
 *       S/E + u16 长度 + 文字  状态或错误
 *       U                     所选应用重新安装过，规则需要重建
 * 输入：F + 1920 字节         要播放的一帧
 *       A + 音源编号           打开麦克风，编号见 MediaRecorder.AudioSource
 *       I                     关闭麦克风
 *       Q                     退出
 */
@SuppressLint({"PrivateApi", "BlockedPrivateApi", "SoonBlockedPrivateApi", "MissingPermission", "NewApi"})
public final class Bridge {
    static final int RATE = 48000, FRAME = 960, BYTES = FRAME * 2;
    static final String SHELL = "com.android.shell";

    static OutputStream out;
    static Context context;
    /** 录音使用的音源，0 为关闭。 */
    static volatile int source;
    static volatile boolean quit;
    static final ArrayBlockingQueue<byte[]> frames = new ArrayBlockingQueue<>(4);

    public static void main(String[] args) {
        out = new FileOutputStream(FileDescriptor.out);
        System.setOut(new PrintStream(new FileOutputStream(FileDescriptor.err), true));
        try {
            Looper.prepareMainLooper();
            switch (args[0]) {
                case "apps":
                    context = context(Process.myUid());
                    listApps();
                    System.exit(0);
                    break;
                case "effects":
                    listEffects();
                    System.exit(0);
                    break;
                case "mute":
                    context = context(Process.myUid());
                    audio().setMicrophoneMute(args[1].equals("on"));
                    System.exit(0);
                    break;
                case "notice":
                    context = context(Process.myUid(), "android");
                    exitWithSystem();
                    System.setOut(new PrintStream(out, true, "UTF-8"));
                    Notice.run();
                    System.exit(0);
                    break;
                case "forget":
                    Notice.forget();
                    System.exit(0);
                    break;
                default:
                    run(Integer.parseInt(args[1]), args[2].split(","));
            }
        } catch (Throwable e) {
            e.printStackTrace();
            if (args[0].equals("notice")) System.out.println("error " + describe(e));
            else send('E', describe(e));
            System.exit(2);
        }
    }

    static void run(int uid, String[] packages) throws Exception {
        if (Process.myUid() != uid) throw new IllegalStateException("切换 UID 失败");
        context = context(uid);
        exitWithSystem();
        Set<Integer> targets = uids(packages);
        if (targets.isEmpty()) throw new IllegalStateException("所选应用未安装");
        if (Build.VERSION.SDK_INT < 33) throw new IllegalStateException("需要 Android 13 或更高版本");

        Class<?> rule = Class.forName("android.media.audiopolicy.AudioMixingRule");
        Class<?> mixType = Class.forName("android.media.audiopolicy.AudioMix");
        Class<?> policyType = Class.forName("android.media.audiopolicy.AudioPolicy");

        Object rules = Class.forName(rule.getName() + "$Builder").getConstructor().newInstance();
        call(rules, "setTargetMixRole", int.class, rule.getField("MIX_ROLE_INJECTOR").getInt(null));
        int matchUid = rule.getField("RULE_MATCH_UID").getInt(null);
        for (int target : targets) {
            rules.getClass().getMethod("addMixRule", int.class, Object.class).invoke(rules, matchUid, target);
        }
        AudioFormat format = new AudioFormat.Builder().setSampleRate(RATE)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT).setChannelMask(AudioFormat.CHANNEL_OUT_STEREO).build();
        Object mixes = Class.forName(mixType.getName() + "$Builder").getConstructor(rule)
                .newInstance(rules.getClass().getMethod("build").invoke(rules));
        call(mixes, "setFormat", AudioFormat.class, format);
        call(mixes, "setRouteFlags", int.class, mixType.getField("ROUTE_FLAG_LOOP_BACK").getInt(null));
        Object mix = mixes.getClass().getMethod("build").invoke(mixes);
        Object policies = Class.forName(policyType.getName() + "$Builder").getConstructor(Context.class).newInstance(context);
        call(policies, "addMix", mixType, mix);
        call(policies, "setLooper", Looper.class, Looper.getMainLooper());
        Object policy = policies.getClass().getMethod("build").invoke(policies);

        int code = (int) AudioManager.class.getMethod("registerAudioPolicy", policyType).invoke(audio(), policy);
        if (code != 0) throw new IllegalStateException("系统拒绝替换麦克风（" + code + "）");
        send('S', "registered");

        thread("play", () -> play(policy, policyType, mix, mixType, format));
        thread("record", Bridge::record);
        thread("stdin", Bridge::readCommands);
        thread("apps", () -> {
            // 规则按 UID 生效，应用重新安装或新建双开后 UID 会变化
            do pause(2000); while (targets.containsAll(uids(packages)));
            signal('U');
        });
        Looper.loop();
    }

    /** 系统界面重启后规则会丢失，本进程随之退出，由 cloud-rvcd 重新启动。 */
    static void exitWithSystem() throws Exception {
        IBinder service = (IBinder) Class.forName("android.os.ServiceManager")
                .getMethod("getService", String.class).invoke(null, Context.AUDIO_SERVICE);
        if (service == null) throw new IllegalStateException("系统尚未启动完成");
        service.linkToDeath(() -> {
            System.err.println("system server died");
            Runtime.getRuntime().halt(3);
        }, 0);
    }

    // ---- 播放到应用 ----

    static void readCommands() {
        DataInputStream in = new DataInputStream(new FileInputStream(FileDescriptor.in));
        try {
            while (true) {
                switch (in.readUnsignedByte()) {
                    case 'F':
                        byte[] frame = new byte[BYTES];
                        in.readFully(frame);
                        if (!frames.offer(frame)) {
                            frames.poll();
                            frames.offer(frame);
                        }
                        break;
                    case 'A': source = in.readUnsignedByte(); break;
                    case 'I': source = 0; break;
                    case 'Q': shutdown(); return;
                    default: throw new IOException("bad command");
                }
            }
        } catch (IOException e) {
            // cloud-rvcd 已退出，继续输出静音
            source = 0;
            System.err.println("daemon gone: " + e);
        }
    }

    static void play(Object policy, Class<?> policyType, Object mix, Class<?> mixType, AudioFormat format) {
        byte[] stereo = new byte[BYTES * 2];
        AudioTrack track = null;
        long due = System.nanoTime();
        while (!quit) {
            try {
                if (track == null) {
                    track = openTrack(policy, policyType, mix, mixType, format);
                    track.play();
                    send('S', "playing");
                    due = System.nanoTime();
                }
                frames.clear(); // 丢弃迟到的帧
                signal('P');
                byte[] mono = frames.poll(60, TimeUnit.MILLISECONDS);
                for (int i = 0; i < BYTES; i += 2) {
                    byte low = mono == null ? 0 : mono[i], high = mono == null ? 0 : mono[i + 1];
                    stereo[2 * i] = stereo[2 * i + 2] = low;
                    stereo[2 * i + 1] = stereo[2 * i + 3] = high;
                }
                int written = track.write(stereo, 0, stereo.length);
                if (written < 0) throw new IOException("AudioTrack " + written);
                // 没有应用录音时，部分手机的 write 不会阻塞
                due = Math.max(due + 20_000_000L, System.nanoTime() - 100_000_000L);
                long early = due - System.nanoTime() - 100_000_000L;
                if (early > 0) TimeUnit.NANOSECONDS.sleep(early);
            } catch (InterruptedException e) {
                return;
            } catch (Exception e) {
                e.printStackTrace();
                send('E', "无法输出声音：" + describe(e));
                if (track != null) track.release();
                track = null;
                pause(500);
            }
        }
    }

    static AudioTrack openTrack(Object policy, Class<?> policyType, Object mix, Class<?> mixType, AudioFormat format)
            throws Exception {
        try {
            AudioTrack track = (AudioTrack) policyType.getMethod("createAudioTrackSource", mixType).invoke(policy, mix);
            if (track != null && track.getState() == AudioTrack.STATE_INITIALIZED) return track;
        } catch (ReflectiveOperationException e) {
            e.printStackTrace();
        }
        if (Build.VERSION.SDK_INT < 34) throw new IOException("系统未提供虚拟麦克风");
        // 手动创建，并指定调用方包名
        AudioAttributes.Builder attributes = new AudioAttributes.Builder();
        AudioAttributes.Builder.class.getMethod("addTag", String.class)
                .invoke(attributes, "addr=" + mixType.getMethod("getRegistration").invoke(mix));
        AudioAttributes built = attributes.build();
        Field usage = AudioAttributes.class.getDeclaredField("mUsage");
        usage.setAccessible(true);
        usage.setInt(built, AudioAttributes.class.getField("USAGE_VIRTUAL_SOURCE").getInt(null));
        return new AudioTrack.Builder().setContext(context).setAudioAttributes(built).setAudioFormat(format)
                .setBufferSizeInBytes(AudioTrack.getMinBufferSize(RATE, format.getChannelMask(), format.getEncoding()))
                .build();
    }

    // ---- 录音 ----

    static void record() {
        byte[] message = new byte[1 + BYTES];
        message[0] = 'M';
        while (!quit) {
            int source = Bridge.source;
            if (source == 0) {
                pause(50);
                continue;
            }
            AudioRecord mic = null;
            AcousticEchoCanceler canceler = null;
            try {
                shareMicrophone(true);
                int size = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                mic = new AudioRecord.Builder().setContext(context)
                        .setAudioSource(source)
                        .setPrivacySensitive(false)
                        .setAudioFormat(new AudioFormat.Builder().setSampleRate(RATE)
                                .setEncoding(AudioFormat.ENCODING_PCM_16BIT).setChannelMask(AudioFormat.CHANNEL_IN_MONO).build())
                        .setBufferSizeInBytes(Math.max(size, BYTES * 4)).build();
                // 部分手机默认不启用；普通录音启用后不一定有效
                if (source == MediaRecorder.AudioSource.VOICE_COMMUNICATION && AcousticEchoCanceler.isAvailable()) {
                    canceler = AcousticEchoCanceler.create(mic.getAudioSessionId());
                    if (canceler != null) canceler.setEnabled(true);
                }
                mic.startRecording();
                if (mic.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) throw new IOException("麦克风无法启动");
                boolean told = false;
                int silenced = 0;
                for (int n = 1; source == Bridge.source && !quit; n++) {
                    for (int have = 0; have < BYTES; ) {
                        int got = mic.read(message, 1 + have, BYTES - have);
                        if (got <= 0) throw new IOException("AudioRecord " + got);
                        have += got;
                    }
                    synchronized (out) {
                        out.write(message);
                    }
                    if (n % 10 == 0) {
                        AudioRecordingConfiguration now = mic.getActiveRecordingConfiguration();
                        silenced = now != null && now.isClientSilenced() ? silenced + 1 : 0;
                        // 无障碍设置变化时系统会重置名单
                        if (silenced == 1 || n % 250 == 0) shareMicrophone(true);
                        if (silenced == 4) {
                            // 重新打开后系统会重新判断
                            send('E', "麦克风被系统静音，可能被其他应用占用");
                            break;
                        }
                        if (!told && silenced == 0 && n >= 50) {
                            StringBuilder text = new StringBuilder("recording, source " + source);
                            if (now != null) for (AudioEffect.Descriptor effect : now.getClientEffects()) {
                                text.append(", ").append(effect.name).append(" / ").append(effect.implementor);
                            }
                            send('S', text.toString());
                            told = true;
                        }
                    }
                }
            } catch (Exception e) {
                e.printStackTrace();
                send('E', "输入设备不可用（" + describe(e) + "）");
                pause(1000);
            } finally {
                if (canceler != null) canceler.release();
                if (mic != null) mic.release();
            }
            if (Bridge.source == 0) send('S', "idle");
        }
    }

    /** 系统同一时间只允许一个普通应用录音，无障碍服务除外，因此把本进程加入无障碍名单。 */
    static void shareMicrophone(boolean on) {
        try {
            Set<Integer> uids = new LinkedHashSet<>();
            AccessibilityManager manager = (AccessibilityManager) context.getSystemService(Context.ACCESSIBILITY_SERVICE);
            for (AccessibilityServiceInfo info :
                    manager.getEnabledAccessibilityServiceList(AccessibilityServiceInfo.FEEDBACK_ALL_MASK)) {
                ResolveInfo service = info.getResolveInfo();
                if (service != null) uids.add(service.serviceInfo.applicationInfo.uid);
            }
            if (on) uids.add(Process.myUid());
            int[] list = new int[uids.size()];
            int i = 0;
            for (int uid : uids) list[i++] = uid;
            Class.forName("android.media.AudioSystem").getMethod("setA11yServicesUids", int[].class).invoke(null, (Object) list);
        } catch (Exception e) {
            System.err.println("cannot share the microphone: " + describe(e));
        }
    }

    static void shutdown() {
        quit = true;
        if (source != 0) shareMicrophone(false);
        System.exit(0); // 进程结束后系统会移除规则
    }

    // ---- 工具 ----

    static AudioManager audio() throws Exception {
        Constructor<AudioManager> constructor = AudioManager.class.getDeclaredConstructor(Context.class);
        constructor.setAccessible(true);
        return constructor.newInstance(context);
    }

    /** 创建系统 Context，包名与当前用户对应。 */
    static Context context(int uid) throws Exception {
        return context(uid, uid == 0 ? "root" : SHELL);
    }

    static Context context(int uid, String name) throws Exception {
        Class<?> threads = Class.forName("android.app.ActivityThread");
        Constructor<?> constructor = threads.getDeclaredConstructor();
        constructor.setAccessible(true);
        Object thread = constructor.newInstance();
        set(threads, "sCurrentActivityThread", null, thread);
        set(threads, "mSystemThread", thread, true);
        try {
            // 读取应用名称时需要屏幕配置
            Class<?> controller = Class.forName("android.app.ConfigurationController");
            Constructor<?> create = controller.getDeclaredConstructor(Class.forName("android.app.ActivityThreadInternal"));
            create.setAccessible(true);
            set(threads, "mConfigurationController", thread, create.newInstance(thread));
        } catch (ReflectiveOperationException e) {
            System.err.println("no configuration: " + describe(e));
        }
        Context system = (Context) threads.getMethod("getSystemContext").invoke(thread);
        Context result = new ContextWrapper(system) {
            @Override public String getPackageName() { return name; }
            @Override public String getOpPackageName() { return name; }
            @Override public Context getApplicationContext() { return this; }
            @Override public Context createAttributionContext(String tag) { return this; }
            @Override public AttributionSource getAttributionSource() {
                return new AttributionSource.Builder(uid).setPackageName(uid == 0 ? null : name).build();
            }
        };
        // 部分系统类从这里获取包名
        Application app = new Application();
        set(ContextWrapper.class, "mBase", app, result);
        set(threads, "mInitialApplication", thread, app);
        return result;
    }

    /** 包含双开应用。 */
    static Set<Integer> uids(String[] packages) {
        PackageManager manager = context.getPackageManager();
        Set<Integer> users = new LinkedHashSet<>();
        users.add(0);
        try {
            Object service = context.getSystemService("user");
            for (Object user : (List<?>) service.getClass().getMethod("getUsers").invoke(service)) {
                users.add(user.getClass().getField("id").getInt(user));
            }
        } catch (Exception onlyMainUser) {
            // 无法读取用户列表，只处理主用户
        }
        Set<Integer> found = new LinkedHashSet<>();
        for (String name : packages) {
            for (int user : users) {
                try {
                    int uid = (int) PackageManager.class.getMethod("getPackageUidAsUser", String.class, int.class)
                            .invoke(manager, name, user);
                    if (uid >= Process.FIRST_APPLICATION_UID) found.add(uid);
                } catch (Exception notInstalled) {
                    // 该用户没有安装
                }
            }
        }
        return found;
    }

    /** 列出有录音权限的应用，每行：包名、名称、是否系统应用。 */
    static void listApps() throws IOException {
        PackageManager manager = context.getPackageManager();
        StringBuilder text = new StringBuilder();
        for (android.content.pm.PackageInfo info : manager.getInstalledPackages(PackageManager.GET_PERMISSIONS)) {
            ApplicationInfo app = info.applicationInfo;
            if (app == null || app.uid < Process.FIRST_APPLICATION_UID || info.requestedPermissions == null) continue;
            for (String permission : info.requestedPermissions) {
                if (!permission.equals(android.Manifest.permission.RECORD_AUDIO)) continue;
                boolean system = (app.flags & ApplicationInfo.FLAG_SYSTEM) != 0;
                String label = String.valueOf(manager.getApplicationLabel(app)).replaceAll("[\\t\\r\\n]", " ");
                text.append(info.packageName).append('\t').append(label).append('\t').append(system ? 1 : 0).append('\n');
                break;
            }
        }
        out.write(text.toString().getBytes(StandardCharsets.UTF_8));
        out.flush();
    }

    /**
     * 列出系统声明支持的录音处理，无法读取时不输出。
     * 名称和实现编号由厂商决定，只能按类型识别；同一类型有多个时，系统使用第一个。
     */
    static void listEffects() throws Exception {
        AudioEffect.Descriptor[] found = AudioEffect.queryEffects();
        if (found == null) return;
        JSONArray list = new JSONArray();
        Object[][] kinds = {{"aec", AudioEffect.EFFECT_TYPE_AEC}, {"ns", AudioEffect.EFFECT_TYPE_NS}, {"agc", AudioEffect.EFFECT_TYPE_AGC}};
        for (Object[] kind : kinds) {
            for (AudioEffect.Descriptor effect : found) {
                if (!kind[1].equals(effect.type)) continue;
                String by = effect.implementor == null ? "" : effect.implementor.trim();
                list.put(new JSONObject().put("kind", kind[0]).put("by", by));
                break;
            }
        }
        out.write(list.toString().getBytes(StandardCharsets.UTF_8));
        out.flush();
    }

    static void set(Class<?> type, String name, Object target, Object value) throws ReflectiveOperationException {
        Field field = type.getDeclaredField(name);
        field.setAccessible(true);
        field.set(target, value);
    }

    static void call(Object target, String method, Class<?> type, Object value) throws ReflectiveOperationException {
        target.getClass().getMethod(method, type).invoke(target, value);
    }

    static void signal(char kind) {
        synchronized (out) {
            try {
                out.write(kind);
            } catch (IOException daemonGone) {
                // 继续播放静音
            }
        }
    }

    static void send(char kind, String text) {
        byte[] data = text.getBytes(StandardCharsets.UTF_8);
        byte[] message = new byte[3 + data.length];
        message[0] = (byte) kind;
        message[1] = (byte) (data.length >> 8);
        message[2] = (byte) data.length;
        System.arraycopy(data, 0, message, 3, data.length);
        System.err.println(kind + " " + text);
        synchronized (out) {
            try {
                out.write(message);
            } catch (IOException daemonGone) {
            }
        }
    }

    static String describe(Throwable e) {
        while (e.getCause() != null) e = e.getCause();
        return e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
    }

    static void thread(String name, Runnable body) {
        Thread thread = new Thread(() -> {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
            body.run();
        }, name);
        thread.start();
    }

    static void pause(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }
}
