package org.rideassistant.dialog;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.res.Configuration;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.os.Bundle;
import android.text.*;
import android.text.style.RelativeSizeSpan;
import android.view.*;
import android.view.inputmethod.InputMethodManager;
import android.widget.*;
import org.json.*;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.*;

/** One foreground question. The ride executor has already paused before launch. */
public final class DialogActivity extends Activity {
    private final ExecutorService writer = Executors.newSingleThreadExecutor();
    private final Socket socket = new Socket();
    private JSONObject question, selected;
    private LinearLayout panel;
    private ScrollView scroll;
    private boolean shown, submitted, editing;
    private String draft = "";
    private static final int INK = 0xff222329, MUTED = 0xff60636b, ORANGE = 0xffff6427,
            EMPHASIS = 0xffbd4008, PICKUP = 0xff02b17c, TINT = 0xfffff3eb,
            LINE = 0xffe1e3e7, SURFACE = 0xfff6f7f9, WHITE = Color.WHITE;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        int port = getIntent().getIntExtra("port", 0);
        String token = getIntent().getStringExtra("token");
        if (state != null || port < 1 || port > 65535 || token == null || !token.matches("[a-f0-9]{64}")) {
            finish();
            return;
        }
        setFinishOnTouchOutside(false);
        panel = column();
        panel.setPadding(dp(20), dp(10), dp(20), dp(18));
        scroll = new ScrollView(this);
        scroll.setBackground(box(WHITE, WHITE, 20));
        scroll.setClipToOutline(true);
        scroll.addView(panel);
        setContentView(scroll);
        resize();
        add(label("正在读取行程…", 16, INK, false), 6);
        new Thread(() -> connect(port, token), "dialog-reader").start();
    }

    private void connect(int port, String token) {
        try {
            socket.connect(new InetSocketAddress("127.0.0.1", port), 4000);
            socket.setSoTimeout(10000);
            BufferedReader in = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.UTF_8));
            write(new JSONObject().put("hello", token));
            JSONObject data = new JSONObject(in.readLine());
            String id = data.getString("id");
            socket.setSoTimeout(0);
            runOnUiThread(() -> {
                if (isFinishing()) return;
                question = data;
                render();
                scroll.postOnAnimation(this::reportShown);
            });
            if (!id.equals(new JSONObject(in.readLine()).getString("accepted"))) throw new IOException();
            runOnUiThread(this::finish);
        } catch (Exception e) {
            runOnUiThread(this::finish);
        }
    }

    private void write(JSONObject message) throws IOException {
        socket.getOutputStream().write((message.toString() + "\n").getBytes(StandardCharsets.UTF_8));
    }

    private void send(JSONObject message) {
        writer.execute(() -> {
            try { write(message); }
            catch (IOException e) { runOnUiThread(this::finish); }
        });
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused && scroll != null) scroll.postOnAnimation(this::reportShown);
    }

    private void reportShown() {
        if (isFinishing() || shown || !hasWindowFocus() || question == null) return;
        try {
            send(new JSONObject().put("shown", question.getString("id")));
            shown = true;
        } catch (JSONException e) { finish(); }
    }

    private void answer(String action, String key, String value) {
        if (!shown || submitted || isFinishing()) return;
        submitted = true;
        try {
            JSONObject reply = new JSONObject().put("id", question.getString("id"))
                    .put("version", question.getInt("version")).put("action", action);
            if (key != null) reply.put(key, value);
            send(reply);
        } catch (JSONException e) { finish(); }
    }

    @Override public boolean dispatchTouchEvent(MotionEvent event) {
        // Consume extra taps here while waiting for the host to acknowledge the reply.
        return submitted || super.dispatchTouchEvent(event);
    }

    private void end() {
        if (submitted || !shown) return;
        new AlertDialog.Builder(this).setTitle("结束本次查询？")
                .setNegativeButton("继续选择", null)
                .setPositiveButton("结束查询", (d, which) -> answer("cancel", null, null)).show();
    }

    @Override public void onBackPressed() {
        if (editing) edit(false);
        else end();
    }

    @Override protected void onStop() {
        super.onStop();
        if (!isFinishing()) finish();
        try { socket.close(); } catch (IOException ignored) {}
        writer.shutdownNow();
    }

    private int dp(int n) { return Math.round(n * getResources().getDisplayMetrics().density); }

    private void resize() {
        // Keep the map visible above the panel and the controls within thumb reach.
        Window window = getWindow();
        window.setGravity(Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        WindowManager.LayoutParams params = window.getAttributes();
        params.y = dp(10);
        params.width = Math.min(dp(450), getResources().getDisplayMetrics().widthPixels - dp(16));
        params.height = WindowManager.LayoutParams.WRAP_CONTENT;
        window.setAttributes(params);
    }

    @Override public void onConfigurationChanged(Configuration config) {
        super.onConfigurationChanged(config);
        resize();
        if (question != null && !submitted) render();
    }

    private GradientDrawable box(int bg, int border, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setCornerRadius(dp(radius));
        shape.setColor(bg);
        if (border != bg) shape.setStroke(dp(1), border);
        return shape;
    }

    private LinearLayout column() {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        return layout;
    }

    private TextView label(String value, int size, int color, boolean bold) {
        TextView t = new TextView(this);
        t.setText(value);
        t.setTextSize(size);
        t.setTextColor(color);
        if (bold) t.setTypeface(Typeface.DEFAULT_BOLD);
        t.setGravity(Gravity.CENTER_VERTICAL);
        t.setLineSpacing(dp(2), 1);
        return t;
    }

    private void add(View child, int top) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(top);
        panel.addView(child, lp);
    }

    private void half(LinearLayout row, View child, int left) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, -2, 1);
        lp.leftMargin = dp(left);
        row.addView(child, lp);
    }

    private void location(String text, boolean pickup, int top) {
        LinearLayout row = new LinearLayout(this);
        View mark = new View(this);
        int color = pickup ? PICKUP : ORANGE;
        mark.setBackground(box(color, color, 4));
        LinearLayout.LayoutParams dot = new LinearLayout.LayoutParams(dp(8), dp(8));
        TextView name = label(text, 15, INK, false);
        dot.topMargin = (name.getLineHeight() - dot.height) / 2;
        row.addView(mark, dot);
        half(row, name, 9);
        row.setContentDescription((pickup ? "上车点，" : "下车点，") + text);
        add(row, top);
    }

    private void styleButton(Button button, GradientDrawable shape) {
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x16000000), shape, null));
    }

    private Button button(String text, boolean primary, View.OnClickListener click) {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setText(text);
        b.setTextSize(primary ? 18 : 16);
        b.setTypeface(primary ? Typeface.DEFAULT_BOLD : Typeface.DEFAULT);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setMinHeight(dp(52));
        b.setPadding(dp(10), dp(10), dp(10), dp(10));
        b.setTextColor(primary ? WHITE : INK);
        GradientDrawable bg = box(primary ? ORANGE : SURFACE, primary ? ORANGE : SURFACE, 28);
        if (primary) {
            bg.setOrientation(GradientDrawable.Orientation.LEFT_RIGHT);
            bg.setColors(new int[]{0xffff772e, 0xffff541c});
        }
        styleButton(b, bg);
        b.setStateListAnimator(null);
        b.setFilterTouchesWhenObscured(true);
        b.setOnClickListener(click);
        return b;
    }

    private Button link(String title, View.OnClickListener click) {
        Button b = button(title, false, click);
        b.setTextColor(MUTED);
        b.setTextSize(14);
        b.setMinHeight(dp(48));
        styleButton(b, box(Color.TRANSPARENT, Color.TRANSPARENT, 10));
        return b;
    }

    private void enable(Button b, boolean active) {
        b.setEnabled(active);
        b.setAlpha(active ? 1f : .5f);
    }

    private void render() {
        panel.removeAllViews();
        scroll.scrollTo(0, 0);
        boolean quote = "quote".equals(question.optString("kind"));
        LinearLayout header = new LinearLayout(this);
        header.setGravity(Gravity.CENTER_VERTICAL);
        TextView brand = label("打车助手", 14, MUTED, true);
        brand.setCompoundDrawablesWithIntrinsicBounds(R.drawable.car, 0, 0, 0);
        brand.setCompoundDrawablePadding(dp(6));
        brand.setMinHeight(dp(44));
        half(header, brand, 0);
        if (!quote) header.addView(link(editing ? "返回" : "取消", v -> {
            if (editing) edit(false); else end();
        }));
        add(header, 0);
        if (quote) { fare(); return; }
        String role = "departure".equals(question.optString("field")) ? "上车" : "下车";
        String mode = question.optString("mode");
        boolean confirm = "confirm".equals(mode);
        boolean describe = "describe".equals(mode);
        String title = editing || describe ? "补充" + role + "位置" :
                confirm ? "确认" + role + "点" : "您想在哪里" + role + "？";
        add(label(title, 22, INK, true), 0);
        location(question.optString("parent"), "departure".equals(question.optString("field")), 8);
        if (editing || describe) { manual(); return; }
        if (confirm) {
            JSONObject point = question.optJSONObject("current");
            boolean changed = "suggested_stop".equals(point.optString("id"));
            add(label(changed ? "滴滴提示需要调整接送点，建议改到" : "滴滴当前选择的位置", 14, MUTED, false), 18);
            add(label(point.optString("name"), 19, INK, true), 6);
            if (!point.optString("address").isEmpty()) add(label(point.optString("address"), 14, MUTED, false), 4);
            add(button("在这里" + role, true, v -> answer("confirm_place", null, null)), 22);
            add(button("其他位置", false, v -> edit(true)), 10);
            return;
        }
        choices(role);
    }

    private void choices(String role) {
        JSONArray options = question.optJSONArray("options");
        boolean grid = getResources().getConfiguration().screenWidthDp >= 350
                && getResources().getConfiguration().orientation != Configuration.ORIENTATION_LANDSCAPE
                && getResources().getConfiguration().fontScale <= 1.2f;
        for (int i = 0; i < options.length(); i++) {
            JSONObject o = options.optJSONObject(i);
            grid &= o.optString("label").length() <= 6 && o.optString("address").isEmpty();
        }
        LinearLayout row = null;
        for (int i = 0; i < options.length(); i++) {
            JSONObject o = options.optJSONObject(i);
            if (!grid || i % 2 == 0) {
                row = new LinearLayout(this);
                add(row, i == 0 ? 20 : 10);
            }
            String text = o.optString("label");
            if (!o.optString("address").isEmpty()) text += "\n" + o.optString("address");
            Button b = button(text, false, v -> {
                selected = o;
                int y = scroll.getScrollY();
                render();
                scroll.post(() -> scroll.scrollTo(0, y));
            });
            boolean checked = o == selected;
            styleButton(b, box(checked ? TINT : WHITE, checked ? ORANGE : LINE, 10));
            if (checked) {
                b.setSelected(true);
                b.setTextColor(EMPHASIS);
                b.setTypeface(Typeface.DEFAULT_BOLD);
                b.setForeground(getDrawable(R.drawable.selected));
                b.setForegroundGravity(Gravity.BOTTOM | Gravity.END);
                if (!grid) b.setPadding(dp(14), dp(10), dp(30), dp(10));
            }
            if (!grid) b.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
            half(row, b, grid && i % 2 != 0 ? 10 : 0);
        }
        Button submit = button(selected == null ? "请选择" + role + "点" : "确认选择 · " + selected.optString("label"),
                true, v -> answer("choose", "option", selected.optString("id")));
        enable(submit, selected != null);
        add(submit, 20);
        if ("place_detail".equals(question.optString("kind"))) {
            add(link("其他位置", v -> edit(true)), 4);
        }
    }

    private void edit(boolean value) {
        editing = value;
        if (!value) getSystemService(InputMethodManager.class).hideSoftInputFromWindow(scroll.getWindowToken(), 0);
        render();
    }

    private void manual() {
        EditText input = new EditText(this);
        input.setHint("输入入口、楼栋或附近路口");
        input.setTextSize(16);
        input.setTextColor(INK);
        input.setSingleLine();
        input.setFilters(new InputFilter[]{new InputFilter.LengthFilter(300)});
        input.setMinHeight(dp(56));
        input.setPadding(dp(12), 0, dp(12), 0);
        input.setBackground(box(SURFACE, LINE, 10));
        add(input, 18);
        add(link("切换输入法", v -> getSystemService(InputMethodManager.class).showInputMethodPicker()), 0);
        Button submit = button("确认位置", true, v -> answer("provide_place_detail", "detail", draft.trim()));
        add(submit, 6);
        input.addTextChangedListener(new TextWatcher() {
            public void afterTextChanged(Editable s) {
                draft = s.toString();
                enable(submit, draft.trim().codePointCount(0, draft.trim().length()) >= 2);
            }
            public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            public void onTextChanged(CharSequence s, int start, int before, int count) {}
        });
        input.setText(draft);
        input.setSelection(draft.length());
        input.requestFocus();
    }

    private void feeLine(String title, String value) {
        LinearLayout row = new LinearLayout(this);
        half(row, label(title, 14, MUTED, false), 0);
        TextView price = label(value, 14, INK, false);
        price.setGravity(Gravity.END);
        half(row, price, 6);
        add(row, 6);
    }

    private void fare() {
        add(label("确认预估车费", 22, INK, true), 0);
        String route = question.optString("route");
        String[] stops = route.split(" → ", -1);
        if (stops.length == 2) {
            location(stops[0], true, 12);
            location(stops[1], false, 5);
        } else add(label(route, 15, INK, false), 10);
        View divider = new View(this);
        divider.setMinimumHeight(1);
        divider.setBackgroundColor(LINE);
        add(divider, 16);
        add(label(question.optString("vehicle") + " · 预估总价", 14, MUTED, false), 14);
        String total = question.optString("total");
        TextView price = label(total, total.length() > 10 ? 24 : 38, INK, true);
        SpannableString amount = new SpannableString(total);
        if (total.startsWith("¥")) amount.setSpan(new RelativeSizeSpan(.64f), 0, 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        price.setText(amount);
        add(price, 0);
        if (question.has("base")) {
            feeLine("车费", question.optString("base"));
            feeLine("高速路桥费", question.optString("fee"));
        }
        JSONArray notes = question.optJSONArray("conditions");
        for (int i = 0; i < notes.length(); i++) add(label(notes.optString(i), 14, MUTED, false), 6);
        String notice = question.optBoolean("verified") ? "" : "行程细节尚未完全核实，仅确认当前页面价格。";
        if (question.has("warning")) notice += (notice.isEmpty() ? "" : "\n") + question.optString("warning");
        if (!notice.isEmpty()) {
            TextView warning = label(notice, 14, EMPHASIS, false);
            warning.setBackground(box(TINT, TINT, 10));
            warning.setPadding(dp(12), dp(10), dp(12), dp(10));
            add(warning, 12);
        }
        add(button("接受报价", true, v -> answer("accept_quote", null, null)), 22);
        add(button("不接受，结束查询", false, v -> answer("reject_quote", null, null)), 10);
    }
}
