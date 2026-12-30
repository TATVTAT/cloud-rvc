package com.cloudrvc;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.drawable.Icon;
import android.os.Build;
import android.os.Process;
import android.service.notification.StatusBarNotification;
import android.system.Os;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStreamReader;
import java.lang.reflect.Proxy;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executor;

/**
 * 常驻通知，由 cloud-rvcd 用 app_process 启动。
 *
 * 输入：每行一个 JSON，即通知的内容；输入结束后移除通知并退出
 * 输出：每行一个被点击的按钮，open 表示点击通知本身，removed 表示通知被划掉，lost 表示打不开模块页面；
 * 首次显示后输出 ready
 */
final class Notice {
    static final String CHANNEL = "cloud_rvc", MODULE = "cloud_rvc", NAME = "cloud-rvc";
    static final int ID = 0x525643, BLUE = 0xFF2F5BD8;
    static final boolean XIAOMI = "Xiaomi".equalsIgnoreCase(Build.MANUFACTURER);

    static void run() throws Exception {
        Context context = Bridge.context;
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(CHANNEL, NAME, NotificationManager.IMPORTANCE_LOW);
        channel.setShowBadge(false);
        create(channel);
        Icon icon = icon(false), tile = icon(true);
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        boolean ready = false;
        for (String line; (line = in.readLine()) != null; ) {
            JSONObject card = new JSONObject(line);
            String title = card.getString("title"), text = card.getString("text");
            Notification.Builder builder = new Notification.Builder(context, CHANNEL)
                    .setSmallIcon(icon).setColor(BLUE).setContentTitle(title).setContentText(text)
                    .setContentIntent(button(context, "open", () -> open(context)))
                    .setDeleteIntent(button(context, "removed", () -> System.out.println("removed")))
                    .setOngoing(true).setOnlyAlertOnce(true).setCategory(Notification.CATEGORY_SERVICE)
                    .setGroup(NAME);
            long since = card.optLong("since");
            builder.setShowWhen(since > 0).setUsesChronometer(since > 0);
            if (since > 0) builder.setWhen(since);
            JSONArray list = card.getJSONArray("buttons");
            List<Notification.Action> actions = new ArrayList<>();
            for (int i = 0; i < list.length(); i++) {
                String id = list.getJSONArray(i).getString(0);
                Notification.Action action = new Notification.Action.Builder(icon, list.getJSONArray(i).getString(1),
                        button(context, id, () -> System.out.println(id)))
                        .setAuthenticationRequired(id.equals("restore")).build(); // 恢复原声前需要解锁
                // 小米系统未展开时只显示第一个按钮
                boolean first = XIAOMI && id.equals(card.optString("main"));
                actions.add(first ? 0 : actions.size(), action);
            }
            builder.setActions(actions.toArray(new Notification.Action[0]));
            builder.getExtras().putString("android.substName", NAME);
            builder.getExtras().putParcelable("miui.appIcon", tile);
            builder.getExtras().putString("miui.substName", NAME);
            builder.getExtras().putBoolean("miui.showAction", true);
            // Android 16 起可在状态栏显示
            builder.getExtras().putBoolean("android.requestPromotedOngoing", since > 0);
            builder.getExtras().putString("android.shortCriticalText", card.optString("brief"));
            manager.notify(ID, builder.build());
            if (ready) continue;
            if (!shown(manager)) throw new IllegalStateException("已被系统拦截");
            System.out.println("ready");
            ready = true;
        }
        manager.cancel(ID);
    }

    /** root 发出的通知归系统（uid 1000）所有，渠道也必须建在系统名下，否则通知会被丢弃。 */
    static void create(NotificationChannel channel) throws ReflectiveOperationException {
        Object service = NotificationManager.class.getMethod("getService").invoke(null);
        Class<?> slice = Class.forName("android.content.pm.ParceledListSlice");
        Class.forName("android.app.INotificationManager")
                .getMethod("createNotificationChannelsForPackage", String.class, int.class, slice)
                .invoke(service, "android", Process.SYSTEM_UID,
                        slice.getConstructor(List.class).newInstance(Collections.singletonList(channel)));
    }

    /** 卸载模块时删除通知渠道，只能由系统用户删除。 */
    static void forget() throws Exception {
        Os.setuid(Process.SYSTEM_UID);
        Object service = NotificationManager.class.getMethod("getService").invoke(null);
        Class.forName("android.app.INotificationManager")
                .getMethod("deleteNotificationChannel", String.class, String.class).invoke(service, "android", CHANNEL);
    }

    /** 通知被丢弃时系统不会报错，因此查询是否已显示。 */
    static boolean shown(NotificationManager manager) throws InterruptedException {
        for (int i = 0; i < 20; i++) {
            for (StatusBarNotification active : manager.getActiveNotifications()) {
                if (active.getId() == ID) return true;
            }
            Thread.sleep(100);
        }
        return false;
    }

    /** 尚未点击的按钮，更新通知时继续使用。 */
    static final Map<String, PendingIntent> buttons = new ConcurrentHashMap<>();

    /**
     * 本进程没有注册到系统，收不到广播，因此使用一次性的 PendingIntent：点击后系统将其作废，并通知监听者。
     * 广播本身没有接收者。
     */
    static PendingIntent button(Context context, String id, Runnable click) throws ReflectiveOperationException {
        PendingIntent old = buttons.get(id);
        if (old != null) return old;
        Intent intent = new Intent(NAME + "/" + UUID.randomUUID()).setPackage("android");
        PendingIntent button = PendingIntent.getBroadcast(context, 0, intent,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_ONE_SHOT);
        Class<?> type = Class.forName("android.app.PendingIntent$CancelListener");
        Object listener = Proxy.newProxyInstance(type.getClassLoader(), new Class<?>[]{type}, (self, method, args) -> {
            switch (method.getName()) {
                case "hashCode": return id.hashCode();
                case "equals": return self == args[0];
                case "onCanceled":
                    buttons.remove(id);
                    click.run();
            }
            return null;
        });
        PendingIntent.class.getMethod("addCancelListener", Executor.class, type).invoke(button, (Executor) Runnable::run, listener);
        buttons.put(id, button);
        return button;
    }

    /** 点击后才查找模块页面：开机后首次解锁前，系统查不到它。 */
    static void open(Context context) {
        System.out.println("open");
        try {
            List<String> start = page(context);
            if (start != null && exec(start)) exec(Arrays.asList("cmd", "statusbar", "collapse"));
            else System.out.println("lost");
        } catch (Exception e) {
            e.printStackTrace();
            System.out.println("lost");
        }
    }

    /** 命令由系统服务执行，SELinux 不允许它写日志文件，因此用管道接收输出。 */
    static boolean exec(List<String> command) throws Exception {
        java.lang.Process process = new ProcessBuilder(command).redirectErrorStream(true).start();
        String output = new String(process.getInputStream().readAllBytes(), StandardCharsets.UTF_8);
        boolean done = process.waitFor() == 0;
        if (!done) System.err.print(output);
        return done;
    }

    /**
     * 在 root 管理器中打开模块页面的命令，各管理器的页面都叫 WebUIActivity。
     * 其他应用也可能有同名页面，没有找到管理器时才使用。
     */
    static List<String> page(Context context) {
        PackageManager packages = context.getPackageManager();
        List<String> other = null;
        for (PackageInfo app : packages.getInstalledPackages(0)) {
            if (app.applicationInfo == null || app.applicationInfo.uid < Process.FIRST_APPLICATION_UID) continue;
            try {
                ActivityInfo[] activities = packages.getPackageInfo(app.packageName, PackageManager.GET_ACTIVITIES).activities;
                for (ActivityInfo activity : activities == null ? new ActivityInfo[0] : activities) {
                    if (!activity.name.endsWith(".WebUIActivity")) continue;
                    boolean apatch = activity.name.startsWith("me.bmax.apatch");
                    List<String> start = Arrays.asList("am", "start", "-a", Intent.ACTION_VIEW, "-n", app.packageName + "/" + activity.name,
                            "-d", apatch ? "apatch://webui/" + MODULE : "ksu://webui?id=" + MODULE,
                            "--es", "id", MODULE, "--es", "name", NAME);
                    if (manager(app.applicationInfo)) return start;
                    if (other == null) other = start;
                }
            } catch (PackageManager.NameNotFoundException removed) {
                // 刚被卸载
            }
        }
        return other;
    }

    /** root 管理器都自带 ksud 或 apd。 */
    static boolean manager(ApplicationInfo app) {
        return new File(app.nativeLibraryDir, "libksud.so").exists() || new File(app.nativeLibraryDir, "libapd.so").exists();
    }

    /** 声波图标。tile：加上底色，小米系统用它代替应用图标。 */
    static Icon icon(boolean tile) {
        Bitmap bitmap = Bitmap.createBitmap(96, 96, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(bitmap);
        if (tile) canvas.drawColor(BLUE);
        float size = tile ? 0.62f : 1;
        canvas.scale(size, size, 48, 48);
        Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        paint.setColor(Color.WHITE);
        paint.setStrokeWidth(9);
        paint.setStrokeCap(Paint.Cap.ROUND);
        int[] heights = {8, 22, 34, 16, 26, 8};
        for (int i = 0; i < heights.length; i++) {
            float x = 13 + i * 14;
            canvas.drawLine(x, 48 - heights[i], x, 48 + heights[i], paint);
        }
        return Icon.createWithBitmap(bitmap);
    }
}
