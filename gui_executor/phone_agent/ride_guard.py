"""Checks current Didi page evidence and quote completion.

This optional policy reads Android accessibility text. It never trusts finish()
messages as page evidence and never fills missing fields from the user's goal.
"""

import base64
import copy
import hashlib
import io
import json
import re
import subprocess
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from PIL import Image

PACKAGE = "com.sdu.didi.psnger"
CN_TZ = timezone(timedelta(hours=8))
PLACEHOLDERS = ("您想去哪里", "您想去哪儿", "你想去哪", "输入目的地", "请输入目的地")
BLOCKED_BUTTONS = (
    "立即叫车", "立即打车", "一键叫车", "确认呼叫", "提交订单", "立即支付", "确认支付", "确认下单",
    "立即呼叫", "呼叫快车", "确认叫车", "预约叫车", "确认预约", "确认用车",
)
VEHICLES = ("快车", "专车", "出租车", "优享", "豪华车", "经济型", "特惠", "商务车", "拼车", "顺风车")
LABELS = {
    "departure": ("起点", "出发地", "上车点", "上车地点", "从"),
    "destination": ("终点", "目的地", "下车点", "下车地点", "到"),
    "departure_time": ("出发时间", "用车时间", "预约时间"),
}
ID_PATTERNS = {
    "departure": r"(?:^|_)(?:start|from|pickup|origin|departure)(?:_|$)",
    "destination": r"(?:^|_)(?:end|to|dropoff|destination)(?:_|$)",
    "departure_time": r"(?:^|_)(?:time|schedule|appointment)(?:_|$)",
}
CANDIDATE_ID = re.compile(
    r"(?:^|_)(?:history|recent|recommend|recommendation|suggestion|suggest|search_results?|poi_results?|"
    r"poi_list|address_list|location_list|result_list)(?:_|$)"
)
CANDIDATE_HEADINGS = {"历史记录", "历史地点", "历史目的地", "历史行程", "最近搜索", "最近使用",
                      "最近行程", "搜索结果", "推荐地点", "常用地点", "猜你想去"}
SEARCH_HEADINGS = {"选择目的地": "destination", "搜索目的地": "destination", "输入目的地": "destination",
                   "选择终点": "destination", "选择上车点": "departure", "搜索上车点": "departure",
                   "选择起点": "departure", "您在哪上车": "departure"}
NATIVE_SEARCH_FIELDS = {
    "poi_select_edit_search_address": "departure",
    "way_point_edit_search_address": "destination",
}
QUOTE_ROOT_ID = re.compile(r"(?:\w+_)?(?:quote_preview|quote_page|ride_quote)(?:_container|_panel|_root)?")
NAVIGATION_LABELS = {"返回", "关闭", "取消", "首页", "关闭弹窗", "返回首页"}


def resource_id(node):
    return node.get("resource-id", "").split("/")[-1].lower()


def editable(node):
    return ("edittext" in node.get("class", "").lower()
            or node.get("editable") == "true")


def search_heading_role(node):
    """Home entry placeholders are not headings of an open search layer."""
    resource = resource_id(node)
    if not editable(node) and (
        resource.startswith(("home_search_box_", "ch_home_search_"))
        or resource == "end_click_view"
    ):
        return None
    return SEARCH_HEADINGS.get(normalized(node["value"]))


def field_role(node):
    """Identify direction from controls, never from similarity to the goal."""
    resource = resource_id(node)
    roles = {field for field in ("departure", "destination")
             if re.search(ID_PATTERNS[field], resource)}
    if len(roles) == 1:
        return roles.pop()
    raw = node.get("content-desc") or node.get("value", "")
    text = normalized(raw)
    for field in ("departure", "destination"):
        if any(text == normalized(label) or text.startswith(normalized(label) + "输入")
               or re.match(re.escape(label) + r"\s*[:：,，]", raw)
               for label in LABELS[field]):
            return field
    return None


def normalized(value):
    return re.sub(r"[\s，,:：。!?！？·]", "", unicodedata.normalize("NFKC", value or ""))


def number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("车费或预算格式错误") from exc
    if not result.is_finite() or result < 0 or result > 1000000:
        raise ValueError("车费或预算超出有效范围")
    return result


def read_ui(device_id, diagnostic_dir=None):
    """Retry a fresh UI dump once; retain failed outputs when a run folder exists."""
    prefix = ["adb", "-s", device_id]
    for attempt in range(2):
        remote = f"/sdcard/ride_guard_{uuid.uuid4().hex}.xml"
        stage, outputs = "导出", {}
        try:
            for stage, command, timeout in [
                ("导出", ["shell", "uiautomator", "dump", "--compressed", remote], 15),
                ("读取", ["exec-out", "cat", remote], 5),
            ]:
                result = subprocess.run(prefix + command, check=True, capture_output=True,
                                        text=True, timeout=timeout)
                outputs[stage] = {"stdout": result.stdout, "stderr": result.stderr}
            stage = "解析"
            ET.fromstring(result.stdout)
            return result.stdout
        except (ET.ParseError, subprocess.SubprocessError, OSError, ValueError) as exc:
            if isinstance(exc, subprocess.SubprocessError):
                outputs[stage] = {}
                for name in ("stdout", "stderr"):
                    value = getattr(exc, name, None) or ""
                    outputs[stage][name] = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
            message = f"页面结构{stage}失败（第{attempt + 1}/2次）：{type(exc).__name__}: {exc}"
            if diagnostic_dir is not None:
                try:
                    folder = Path(diagnostic_dir)
                    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                    path = folder / f"ui_read_{uuid.uuid4().hex}.json"
                    path.write_text(json.dumps({"attempt": attempt + 1, "stage": stage,
                        "error_type": type(exc).__name__, "error": str(exc), "outputs": outputs},
                        ensure_ascii=False, indent=2), encoding="utf-8")
                    message += f"；原始记录：{path}"
                except OSError:
                    pass  # Diagnostic storage must not prevent the fresh retry.
            if attempt:
                raise RuntimeError(message) from exc
            print(f"[UI] {message}；重新导出一次页面", flush=True)
        finally:
            try:
                subprocess.run(prefix + ["shell", "rm", "-f", remote],
                               capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass


def nodes_from_xml(xml):
    nodes = []

    def visit(element, parent=None):
        index = parent
        if element.tag == "node":
            index = len(nodes)
            node = dict(element.attrib)
            node["parent"] = parent
            node["_hidden"] = (
                node.get("visible-to-user", "true") == "false"
                or (parent is not None and nodes[parent]["_hidden"])
            )
            node["value"] = node.get("text", "").strip() or node.get("content-desc", "").strip()
            nodes.append(node)
        for child in element:
            visit(child, index)
    visit(ET.fromstring(xml))
    return nodes


def visible(node):
    return (node.get("package") == PACKAGE
            and not node.get("_hidden", False)
            and not node.get("_candidate", False)
            and not node.get("_outside_scope", False)
            and node.get("visible-to-user", "true") != "false"
            and node.get("bounds") != "[0,0][0,0]")


def descendants(nodes, parent):
    result = []
    for index, node in enumerate(nodes):
        ancestor = index
        while ancestor is not None:
            if ancestor == parent:
                result.append(node)
                break
            ancestor = nodes[ancestor]["parent"]
    return [n for n in result if visible(n) and n["value"]]


def inside_order_card(nodes, x, y, width, height):
    """Protect the compact clickable container, never an entire page ancestor."""
    for button in nodes:
        if not visible(button) or not any(word in button["value"] for word in BLOCKED_BUTTONS):
            continue
        parent = button["parent"]
        while parent is not None:
            card = nodes[parent]
            if visible(card) and card.get("clickable") == "true":
                bounds = bounds_of(card)
                if bounds and contains(card, x, y):
                    l, t, r, b = bounds
                    if (r - l) * (b - t) <= width * height / 4:
                        return True
                break
            parent = card["parent"]
    return False


def candidate_nodes(nodes):
    """Mark candidate subtrees without removing indexes used by parent links.

    A heading may be a child of the whole page. In that case it is not safe to
    exclude its parent; page classification instead refuses completion there.
    """
    roots = {i for i, n in enumerate(nodes) if CANDIDATE_ID.search(resource_id(n))}
    choosing = any(visible(n) and (
        (editable(n) and n.get("focused") == "true")
        or search_heading_role(n) is not None
    ) for n in nodes)
    if choosing:
        roots.update(i for i, n in enumerate(nodes)
                     if "recyclerview" in n.get("class", "").lower()
                     or n.get("class") == "android.widget.ListView")
    for i, n in enumerate(nodes):
        if not visible(n) or normalized(n["value"]) not in CANDIDATE_HEADINGS:
            continue
        parent = n["parent"]
        if parent is not None and nodes[parent]["parent"] is not None:
            group = descendants(nodes, parent)
            if not any(editable(v) or field_role(v) for v in group):
                roots.add(parent)
    result = []
    for i, node in enumerate(nodes):
        ancestor = i
        excluded = False
        while ancestor is not None:
            if ancestor in roots:
                excluded = True
                break
            ancestor = nodes[ancestor]["parent"]
        result.append({**node, "_candidate": excluded})
    return result


def selected_nodes(nodes):
    """Exclude candidates and editable search text from selected-route evidence."""
    marked = candidate_nodes(nodes)
    roots = {i for i, n in enumerate(marked) if visible(n) and QUOTE_ROOT_ID.fullmatch(resource_id(n))}
    outer_roots = set(roots)
    for root in roots:
        ancestor = nodes[root]["parent"]
        while ancestor is not None:
            if ancestor in roots:
                outer_roots.discard(root)
                break
            ancestor = nodes[ancestor]["parent"]
    result = []
    for i, n in enumerate(marked):
        ancestor, inside = i, not roots
        while ancestor is not None and not inside:
            inside = ancestor in roots
            ancestor = nodes[ancestor]["parent"]
        result.append({**n, "_outside_scope": n.get("_outside_scope", False) or editable(n)
                       or not inside or len(outer_roots) > 1})
    return result


def page_kind(nodes):
    if pickup_confirmation_page(nodes):
        return "selection"
    scoped = selected_nodes(nodes)
    texts = [normalized(n["value"]) for n in scoped if visible(n)]
    inputs = [n for n in nodes if visible(n) and editable(n)]
    marked = candidate_nodes(nodes)
    for i, n in enumerate(nodes):
        if not visible(n):
            continue
        resource = resource_id(n)
        picker = re.search(r"(?:^|_)(?:search_page|search_panel|search_sheet|poi_picker|address_picker|location_picker)(?:_|$)", resource)
        modal = (re.search(r"(?:^|_)(?:popup|dialog|overlay|modal|sheet)(?:_|$)", resource)
                 or any(s in n.get("class", "").lower() for s in ("dialog", "popupwindow")))
        if picker or (modal and (marked[i]["_candidate"]
                                 or any(CANDIDATE_ID.search(resource_id(v))
                                        or normalized(v["value"]) in CANDIDATE_HEADINGS
                                        for v in descendants(nodes, i)))):
            return "selection"
    # A search layer wins over a perfectly readable old quote underneath it.
    if (any(n.get("focused") == "true" or field_role(n) for n in inputs)
            or any(search_heading_role(n) is not None for n in scoped if visible(n))
            or any(re.search(r"(?:^|_)(?:search|poi_picker|address_picker)(?:_|$)", resource_id(n))
                   for n in inputs)):
        return "selection"
    if any(t in CANDIDATE_HEADINGS for t in texts):
        return "selection"
    quote_marker = any(
        visible(n) and (
            normalized(n["value"]) in {"报价预览", "选择车型", "车型及价格", "预估车费", "预估费用"}
            or re.search(r"(?:^|_)(?:quote_preview|quote_page|vehicle_selection)(?:_|$)", resource_id(n))
            or (any(word in n["value"] for word in BLOCKED_BUTTONS)
                and resource_id(n) != "ch_oneclick_confirm_callcar")
            or (resource_id(n) == "classify_estimate_recycler"
                and any(resource_id(v) == "tv_fee_msg" for v in descendants(nodes, i)))
        ) for i, n in enumerate(scoped)
    )
    if quote_marker:
        return "quote"
    if any(any(normalized(p) in t for p in PLACEHOLDERS) for t in texts):
        return "home"
    if any(fields_from_nodes(scoped).values()):
        return "form"
    if any(n.get("_candidate") and visible({**n, "_candidate": False}) for n in scoped):
        return "selection"
    return "unknown"


def editing_field(nodes):
    if pickup_confirmation_page(nodes):
        return "departure"
    roles = {field_role(n) for n in nodes
             if visible(n) and editable(n) and n.get("focused") == "true"}
    roles.discard(None)
    if len(roles) == 1:
        return roles.pop()
    headings = {search_heading_role(n) for n in nodes
                if visible(n) and search_heading_role(n) is not None}
    return next(iter(headings)) if len(headings) == 1 else None


def bounds_of(node):
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    return tuple(map(int, match.groups())) if match else None


def _ime_bounds(dump, width, height):
    """None = unknown, () = hidden, otherwise the IME rectangle on the app display."""
    displays = re.split(r"(?m)^\s*Display: mDisplayId=", dump)
    matches = []
    for display in displays:
        if not any("mCurrentFocus=" in line and PACKAGE + "/" in line
                   for line in display.splitlines()):
            continue
        size = re.search(r"mDisplayFrame=Rect\(0, 0 - (\d+), (\d+)\)", display)
        if size and tuple(map(int, size.groups())) == (width, height):
            matches.append(display)
    if len(matches) != 1:
        return None
    states = set()
    for line in matches[0].splitlines():
        if not re.search(r"\b(?:type=ime|mType=ITYPE_IME)\b", line):
            continue
        if re.search(r"\b(?:visible|mVisible)=false\b", line):
            states.add(())  # A hidden input method may still report its old visibleFrame.
            continue
        if not re.search(r"\b(?:visible|mVisible)=true\b", line):
            continue
        rect = re.search(r"\b(?:visibleFrame|mVisibleFrame)=(\[\d+,\d+\]\[\d+,\d+\])", line)
        rect = rect or re.search(r"\b(?:frame|mFrame)=(\[\d+,\d+\]\[\d+,\d+\])", line)
        if not rect:
            return None
        left, top, right, bottom = bounds_of({"bounds": rect[1]})
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            return None
        states.add((left, top, right, bottom))
    return next(iter(states)) if len(states) == 1 else None


def _read_keyboard(device, width, height):
    try:
        output = subprocess.run(
            ["adb", "-s", device, "shell", "dumpsys", "window", "displays"],
            capture_output=True, timeout=1.5, check=True,
        )
        return _ime_bounds(output.stdout.decode(errors="replace"), width, height)
    except (OSError, subprocess.SubprocessError):
        return None


def _advice_visibility(node, width, height, keyboard):
    """Conservative advisory metadata only. Never alter the click guard's nodes."""
    bounds = bounds_of(node)
    if not bounds or not width or not height:
        return "unknown"
    l, t, r, b = bounds
    if r <= l or b <= t:
        return "unknown"
    x1, y1, x2, y2 = max(0, l), max(0, t), min(width, r), min(height, b)
    if x2 <= x1 or y2 <= y1:
        return "occluded"
    if keyboard:
        a, c, d, e = keyboard
        if a <= x1 and c <= y1 and d >= x2 and e >= y2:
            return "occluded"
        if a < x2 and c < y2 and d > x1 and e > y1:
            return "partial"
    if (x1, y1, x2, y2) != bounds:
        return "partial"
    return "unknown" if keyboard is None else "visible"


def _advice_source(nodes, index):
    """Use local group evidence. Different lists can coexist in one editor."""
    while index is not None:
        node = nodes[index]
        rid = resource_id(node)
        if "oneclick" in rid or "shortcut" in rid:
            return "shortcut"
        if re.search(r"(?:^|_)(?:history|recent)(?:_|$)", rid):
            return "history"
        if "recommend" in rid or node["value"].endswith("猜你想去"):
            return "recommendation"
        if re.search(r"(?:search|poi)_results?|^result_list$", rid):
            return "search_result"
        parent = node["parent"]
        if parent is not None:
            if rid == "layout_item":
                # A swipe-to-delete sibling belongs to the history row at this height.
                for item in nodes[index + 1:]:
                    if item["parent"] != parent:
                        continue
                    if resource_id(item) == "layout_item":
                        break
                    if resource_id(item) == "button_delete" and visible(item):
                        return "history"
                if resource_id(nodes[parent]) == "sweep_view" and any(
                        resource_id(n) == "sug_addr" and n["parent"] == index for n in nodes):
                    return "search_result"
            for j in range(index - 1, parent, -1):
                previous = nodes[j]
                if previous["parent"] != parent or not visible(previous):
                    continue
                label = previous["value"]
                if label in {"为你推荐", "推荐地点", "猜你想去"}:
                    return "recommendation"
                if label in {"历史记录", "最近搜索", "历史地点", "最近使用", "历史目的地"}:
                    return "history"
                if label == "搜索结果":
                    return "search_result"
                if resource_id(previous) != rid or not rid:
                    break
        index = parent
    return "unknown"


def contains(node, x, y):
    bounds = bounds_of(node)
    return bool(bounds and bounds[0] <= x < bounds[2] and bounds[1] <= y < bounds[3])


def pickup_confirmation_page(nodes):
    """The native pickup map is a picker even without a focused search box."""
    return (any(visible(n) and resource_id(n) == "tv_search_item_top_content"
                and n["value"] == "请确认上车位置" for n in nodes)
            and any(visible(n) and resource_id(n) == "confirm_guide_destination"
                    and n["value"] == "确认上车点" for n in nodes))


def pickup_rows(nodes):
    if not pickup_confirmation_page(nodes):
        return []
    rows = []
    for i, n in enumerate(nodes):
        if visible(n) and resource_id(n) == "departure_card_item_layout" and n.get("clickable") == "true":
            names = [v for v in descendants(nodes, i)
                     if resource_id(v) == "departure_card_item_name_view"]
            if len(names) == 1:
                rows.append((n, names))
    return rows


def pickup_current(nodes):
    # Only join the two text lines of the same map bubble. A recommendation
    # in the list alone is not evidence that it is currently selected.
    names = []
    if pickup_confirmation_page(nodes):
        for i, n in enumerate(nodes):
            if visible(n) and resource_id(n) == "layout_bubble":
                lines = [v for v in descendants(nodes, i) if resource_id(v) in {"tv_text", "tv_text2"}]
                if lines:
                    names.append("".join(v["value"] for v in lines))
    return names[0] if len(names) == 1 else None


def pickup_name(value):
    """Remove a native selected-pickup label, never normalize place semantics."""
    value = (value or "").strip()
    match = re.fullmatch(r"从\s*(.+?)\s*上车", value)
    return match[1].strip() if match else value


def selected_pickup(nodes):
    marked = candidate_nodes(nodes)
    names = {pickup_name(n["value"]) for i, n in enumerate(nodes)
             if visible(n) and not marked[i]["_candidate"]
             and resource_id(n) == "from_poi_text_view" and n["value"]}
    names -= {"", "当前位置", "定位中", "请输入起点"}
    return next(iter(names)) if len(names) == 1 else None


def suggested_stop(nodes):
    """Read the selected replacement marker, never the first suggestion in a list."""
    controls = {resource_id(n): n["value"] for n in nodes if visible(n) and n["value"]}
    button = controls.get("confirm_guide_destination", "")
    notice = controls.get("iv_station_confirm_content_text", "")
    if not notice or not re.search(r"管制|固定点位|禁止停车|更换|调整至", notice):
        return None
    field = "destination" if "下车" in button else "departure" if "上车" in button else None
    if not field:
        return None
    names = {child["value"] for i, node in enumerate(nodes)
             if visible(node) and resource_id(node) == "search_confirm_map_view"
             for child in descendants(nodes, i) if resource_id(child) == "tv_text"}
    return field, next(iter(names)) if len(names) == 1 else None


def native_poi_cards(nodes):
    """Read native result cards and their own nested choices, not sibling POIs."""
    children = {}
    for i, n in enumerate(nodes):
        if visible(n):
            children.setdefault(n["parent"], []).append((i, n))
    cards = []
    for i, n in enumerate(nodes):
        if not visible(n) or resource_id(n) != "layout_item" or n.get("clickable") != "true":
            continue
        direct = children.get(i, [])
        titles = [v for _, v in direct if resource_id(v) == "content_title" and v["value"]]
        addresses = [v for _, v in direct if resource_id(v) == "sug_addr" and v["value"]]
        if len(titles) != 1 or len(addresses) > 1:
            continue
        # These badges are merged into this native title's accessibility text.
        # Campus names and parentheses remain intact.
        name = re.sub(r"\s*平台认证\s*$", "", titles[0]["value"]).strip()
        name = re.sub(r"(?<=[)）])\s*(?:主校区|分校区)\s*$", "", name).strip()
        if not name:
            continue
        gates = []
        for j, child in direct:
            if child.get("clickable") != "true":
                continue
            labels = [v for _, v in children.get(j, [])
                      if resource_id(v) == "sub_item_content" and v["value"]]
            if len(labels) == 1:
                gates.append({"node": child, "label": labels[0]["value"]})
        cards.append({"index": i, "node": n, "title": titles[0], "name": name,
                      "address": addresses[0] if addresses else None, "gates": gates})
    return cards


def native_poi_row(card, gate=None):
    """Join only the name/address and optional child read from the same card."""
    name = card["name"] + ("-" + gate["label"] if gate else "")
    row = [{**card["title"], "value": name}]
    if card["address"] is not None:
        row.append(card["address"])
    return row


def candidate_at(nodes, x, y, kind):
    """Return the smallest actual row, not text from neighboring candidates."""
    if pickup_confirmation_page(nodes):
        for control, row in pickup_rows(nodes):
            if contains(control, x, y):
                return row
        # Search, back, map and the pickup confirmation button are not POIs.
        return None
    marked = candidate_nodes(nodes)
    hits = [i for i, n in enumerate(nodes) if visible(n) and contains(n, x, y)]
    candidate_hits = [i for i in hits if marked[i].get("_candidate")]
    if not candidate_hits and kind != "selection":
        return None
    # Inputs and navigation controls remain usable on selection pages.
    if any(editable(nodes[i]) for i in hits):
        return None
    candidate_target = any(nodes[i]["value"] or nodes[i].get("clickable") == "true"
                           for i in candidate_hits)
    if not candidate_target and any(field_role(nodes[i]) and not marked[i]["_candidate"] for i in hits):
        return None
    if any(nodes[i]["value"] in NAVIGATION_LABELS | {"清空", "清除", "搜索", "重新搜索"}
           and not marked[i].get("_candidate") for i in hits):
        return None
    if kind == "selection":
        for card in native_poi_cards(nodes):
            if not contains(card["node"], x, y):
                continue
            for gate in card["gates"]:
                if contains(gate["node"], x, y):
                    return native_poi_row(card, gate)
            # Header metadata is selectable; favorite/report controls and gaps
            # between child choices are not evidence for choosing the POI.
            if contains(card["title"], x, y) or (
                card["address"] is not None and contains(card["address"], x, y)
            ):
                return native_poi_row(card)
            return []
    rows = []
    for i in candidate_hits or hits:
        n = nodes[i]
        if re.search(r"(?:^|_)(?:list|results?)(?:_|$)", resource_id(n)):
            continue
        if n.get("clickable") != "true" and not re.search(r"(?:^|_)(?:item|row|card)(?:_|$)", resource_id(n)):
            continue
        group = descendants(nodes, i)
        if not group or any(editable(v) for v in group):
            continue
        # An outer card can wrap multiple clickable rows. Do not let a matching
        # neighbor authorize a tap in a different row. Name/address leaves of
        # the same item are controls too, so exclude those from row detection.
        neighboring_row = False
        for child_index, child in enumerate(nodes):
            if child_index == i or not visible(child) or child.get("clickable") != "true":
                continue
            if re.search(r"(?:^|_)(?:name|title|address|addr|subtitle)(?:_|$)", resource_id(child)):
                continue
            ancestor = child["parent"]
            while ancestor is not None and ancestor != i:
                ancestor = nodes[ancestor]["parent"]
            if ancestor != i:
                continue
            child_group = descendants(nodes, child_index)
            row_like = (
                re.search(r"(?:^|_)(?:item|row|card)(?:_|$)", resource_id(child))
                or any(re.search(r"(?:^|_)(?:name|title|address|addr)(?:_|$)", resource_id(v))
                       for v in child_group)
                or (not resource_id(child) and child_group)
            )
            if row_like and bounds_of(child) and not contains(child, x, y):
                neighboring_row = True
                break
        if neighboring_row:
            continue
        bounds = bounds_of(n)
        if bounds:
            explicit_row = bool(re.search(r"(?:^|_)(?:item|row|card)(?:_|$)", resource_id(n)))
            rows.append((0 if explicit_row else 1, 0 if len(group) > 1 else 1,
                         (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]), i))
    if not rows:
        return []  # A selection tap without an identifiable row is not evidence.
    *_, root = min(rows)
    return descendants(nodes, root)


def candidate_matches(expected, row):
    values = [n["value"] for n in row if n["value"]]
    names = {n["value"] for n in row if re.search(r"(?:^|_)(?:name|title)(?:_|$)", resource_id(n))
             and resource_id(n) not in {"transit_name", "vehicle_name", "city_name", "district_name"}}
    addresses = {n["value"] for n in row if re.search(r"(?:^|_)(?:address|addr|subtitle)(?:_|$)", resource_id(n))}
    if not addresses:
        addresses = {n["value"] for n in row if resource_id(n) == "transit_name"}
    if len(names) > 1 or len(addresses) > 1:
        return False
    if any(place_matches(expected, value) for value in values):
        return True
    if not names:
        names = {v for v in values if normalized(v) == normalized(expected["name"])}
    # Common accessibility layouts expose the two texts without resource IDs.
    if not addresses:
        addresses = set(values) - names
    return (len(names) == 1 and any(place_matches(expected, next(iter(names)) + " " + address)
                                   for address in addresses))


ENTRANCE_SUFFIX = re.compile(
    r"[-—(（]?(?:(?:东|西|南|北|东北|东南|西北|西南|正|侧|中)门|"
    r"[A-Za-z0-9一二三四五六七八九十]+号?(?:门|入口|出入口)|"
    r"(?:东|西|南|北)(?:入口|出入口|上车点))(?:上车点)?[)）]?"
)


def entrance_options(nodes, field, expected):
    """Only actual rows explicitly associated with this exact parent place.

    Full POI names retain their campus/branch. Bare gate names additionally
    require a focused, field-labelled query containing the exact parent name.
    """
    parent = normalized(expected["name"])
    if not parent or parent == "当前位置" or ENTRANCE_SUFFIX.fullmatch(parent):
        return []
    anchored = any(visible(n) and editable(n) and n.get("focused") == "true"
                   and field_role(n) == field and normalized(n["value"]) == parent for n in nodes)
    marked, found = candidate_nodes(nodes), {}
    for index, n in enumerate(nodes):
        if not marked[index]["_candidate"] or not visible(n) or n.get("clickable") != "true":
            continue
        bounds = bounds_of(n)
        if not bounds:
            continue
        row = candidate_at(nodes, (bounds[0]+bounds[2])/2, (bounds[1]+bounds[3])/2, "selection")
        if not row:
            continue
        names = {v["value"] for v in row if re.search(r"(?:^|_)(?:name|title)(?:_|$)", resource_id(v))
                 and resource_id(v) not in {"transit_name", "vehicle_name", "city_name", "district_name"}}
        addresses = {v["value"] for v in row if re.search(r"(?:^|_)(?:address|addr|subtitle)(?:_|$)", resource_id(v))}
        if len(names) != 1 or len(addresses) != 1:
            continue
        name, address = next(iter(names)), next(iter(addresses))
        clean = normalized(name)
        suffix = clean[len(parent):] if clean.startswith(parent) else (clean if anchored else "")
        if not ENTRANCE_SUFFIX.fullmatch(suffix) or not address:
            continue
        key = (clean, normalized(address))
        found[key] = {"name": name, "address": address}
    options = list(found.values())[:6]
    return [{"id": str(i), **value} for i, value in enumerate(options, 1)]


def fields_from_nodes(nodes, *, ambiguous=None):
    """Require an explicit field label or field resource ID, preserving direction."""
    nodes = selected_nodes(nodes)
    result = {}
    for field, labels in LABELS.items():
        candidates, addresses = [], []
        for node in nodes:
            if not visible(node) or not node["value"]:
                continue
            text = node["value"]
            variants = {text, node.get("content-desc", "").strip()} - {""}
            resource = node.get("resource-id", "").split("/")[-1].lower()
            if field == "departure_time" and normalized(text) in {
                "现在", "现在出发", "立即出发", "现在用车", "立即用车"
            }:
                candidates.append(text)
            id_match = re.search(ID_PATTERNS[field], resource)
            if field != "departure_time" and any(s in resource for s in ("time", "date")):
                id_match = False
            inline = any(re.fullmatch(re.escape(label) + r"\s*[:：,，]\s*(.+)", variant)
                         for label in labels for variant in variants)
            if id_match and not inline and normalized(text) not in map(normalized, labels):
                if field != "departure_time" and re.search(r"(?:^|_)(?:address|addr)(?:_|$)", resource):
                    addresses.append(text)
                else:
                    candidates.append(text)
            for label in labels:
                for variant in variants:
                    match = re.fullmatch(re.escape(label) + r"\s*[:：,，]\s*(.+)", variant)
                    if match:
                        candidates.append(match.group(1).strip())
                if any(normalized(v) == normalized(label) for v in variants) and node["parent"] is not None:
                    siblings = descendants(nodes, node["parent"])
                    values = [n["value"] for n in siblings
                              if normalized(n["value"]) != normalized(label)]
                    # A large page container is not a labeled value group.
                    if 1 <= len(values) <= 2:
                        candidates.append(" ".join(values))
        address_values = {normalized(v): v for v in addresses}
        if len(address_values) > 1:
            if ambiguous is not None:
                ambiguous.add(field)
            result[field] = None
            continue
        if address_values:
            address = next(iter(address_values.values()))
            if candidates:
                candidates = [
                    v if normalized(v).endswith(normalized(address)) else (
                        address if normalized(address).startswith(normalized(v)) else v + " " + address
                    )
                    for v in candidates
                ]
            else:
                candidates = [address]
        unique = {normalized(v): v for v in candidates}
        if len(unique) > 1 and ambiguous is not None:
            ambiguous.add(field)
        result[field] = next(iter(unique.values())) if len(unique) == 1 else None
    return result


def visible_place_options(nodes, expected=None):
    """Read individual visible rows; IDs survive reordering, not coordinates."""
    if pickup_confirmation_page(nodes):
        found = {}
        for _, row in pickup_rows(nodes):
            name = row[0]["value"]
            if expected and expected.get("location_type") != "device" and expected["name"] != "当前位置":
                if normalized(expected["name"]) not in normalized(name):
                    continue
            key = (normalized(name), "")
            found[key] = {"id": hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16],
                          "name": name, "address": ""}
        return list(found.values())[:12]
    marked, found = candidate_nodes(nodes), {}
    native = native_poi_cards(nodes)
    native_roots = {card["index"] for card in native}
    for card in native:
        if expected is not None and not candidate_matches(expected, native_poi_row(card)):
            continue
        for gate in card["gates"] or [None]:
            row = native_poi_row(card, gate)
            name, address = row[0]["value"], card["address"]["value"] if card["address"] is not None else ""
            key = (normalized(name), normalized(address))
            ident = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
            found[key] = {"id": ident, "name": name, "address": address}
    for i, node in enumerate(nodes):
        ancestor = i
        while ancestor is not None and ancestor not in native_roots:
            ancestor = nodes[ancestor]["parent"]
        if ancestor in native_roots:
            continue  # Already read with its actual parent/child relationship.
        bounds = bounds_of(node)
        if not bounds or not visible(node) or not marked[i]["_candidate"] or node.get("clickable") != "true":
            continue
        row = candidate_at(nodes, (bounds[0]+bounds[2])/2, (bounds[1]+bounds[3])/2, "selection")
        if not row:
            continue
        if native and expected is not None and not candidate_matches(expected, row):
            continue  # Standalone recommendations must not leak into a native POI's choices.
        names = {n["value"] for n in row if n["value"] and re.search(r"(?:^|_)(?:name|title)(?:_|$)", resource_id(n))}
        addresses = {n["value"] for n in row if n["value"] and re.search(r"(?:^|_)(?:address|addr|subtitle)(?:_|$)", resource_id(n))}
        if len(names) != 1 or len(addresses) > 1:
            continue
        name, address = next(iter(names)), next(iter(addresses), "")
        key = (normalized(name), normalized(address))
        ident = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
        found[key] = {"id": ident, "name": name, "address": address}
    return list(found.values())[:12]


def verified_child_ids(nodes, expected, options):
    """Limit the free-text fallback to distinct controls on one verified POI card."""
    if not expected.get("address"):
        return []
    cards = [c for c in native_poi_cards(nodes)
             if normalized(c["name"]) == normalized(expected["name"])
             and c["address"] and candidate_matches(expected, native_poi_row(c))
             and c["node"].get("enabled") != "false"]
    if len(cards) != 1:
        return []
    card = cards[0]
    by_name = {(normalized(o["name"]), normalized(o["address"])): o["id"] for o in options}
    ids = []
    labels = [normalized(g["label"]) for g in card["gates"]]
    for gate, label in zip(card["gates"], labels):
        bounds = bounds_of(gate["node"])
        if (not label or labels.count(label) != 1 or not bounds
                or gate["node"].get("enabled") == "false"):
            continue
        x, y = (bounds[0]+bounds[2])//2, (bounds[1]+bounds[3])//2
        name = native_poi_row(card, gate)[0]["value"]
        key = normalized(name), normalized(card["address"]["value"])
        if (key in by_name and contains(gate["node"], x, y) and contains(card["node"], x, y)
                and candidate_at(nodes, x, y, "selection") == native_poi_row(card, gate)):
            ids.append(by_name[key])
    return ids[:6]


def detail_in_text(detail, observed):
    detail, seen = normalized(detail), normalized(observed)
    if not detail or "…" in seen or "..." in seen:
        return False
    # 南门 is not 东南门; 2号楼 is not 12号楼. This is text identity,
    # not a classification of which locations need clarification.
    prefix = r"(?<![东西南北])" if detail[0] in "东西南北" else r"(?<![0-9A-Za-z])" if detail[0].isascii() else ""
    return bool(re.search(prefix + re.escape(detail), seen))


def time_key(value, reference):
    """Compare common Chinese dates without silently discarding the day."""
    text = normalized(value)
    if text in {"现在", "现在出发", "立即出发", "现在用车", "立即用车"}:
        return ("now",)
    match = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日?", text)
    iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    day = None
    if match:
        day = (int(match[1] or reference.year), int(match[2]), int(match[3]))
    elif iso:
        day = tuple(int(v) for v in iso.groups())
    else:
        for word, offset in (("今天", 0), ("明天", 1), ("后天", 2)):
            if word in text:
                date = reference + timedelta(days=offset)
                day = (date.year, date.month, date.day)
                break
    # normalized() removes colons, so parse the original NFKC text for hh:mm.
    clock_text = unicodedata.normalize("NFKC", value)
    clock = re.search(r"(\d{1,2})(?:点|时|:)(\d{1,2})?", clock_text)
    if day and clock:
        hour, minute = int(clock[1]), int(clock[2] or 0)
        if "半" in clock_text and clock[2] is None:
            minute = 30
        if any(w in clock_text for w in ("下午", "晚上", "晚间")) and hour < 12:
            hour += 12
        if 0 <= hour < 24 and 0 <= minute < 60:
            try:
                return (datetime(*day, hour, minute, tzinfo=CN_TZ).isoformat(),)
            except ValueError:
                return None
    return None


def place_matches(expected, observed):
    if not observed:
        return False
    if expected.get("location_type") == "device" or expected["name"] == "当前位置":
        # "当前位置" alone does not identify an actual pickup point.
        return False
    name, seen = normalized(expected["name"]), normalized(observed)
    # No truncation, substring-only campus matching or reversed-route matching.
    if not name or "…" in seen or "..." in seen:
        return False
    address = normalized(expected.get("address"))
    if address:
        if not seen.startswith(name):
            return False
        shown_address = seen[len(name):]
        # Preserve parentheses that are part of the address itself; only remove
        # one display wrapper when the direct address comparison did not match.
        return bool(shown_address) and (
            shown_address.endswith(address)
            or (shown_address.startswith("(") and shown_address.endswith(")")
                and shown_address[1:-1].endswith(address))
        )
    return seen == name


def additional_road_fee(nodes):
    """Read separately payable road fees; inconsistent/unknown amounts stay unknown."""
    notes = sorted({n["value"] for n in nodes if visible(n) and resource_id(n) == "communicate_title"
                    and "另付" in n["value"]
                    and not any(w in n["value"] for w in ("无需另付", "不用另付", "不需另付"))})
    amounts = set()
    for note in notes:
        match = re.search(r"(?:高速)?路桥费\s*(?:约|预估|预计)?\s*[¥￥]?\s*(\d+(?:\.\d{1,2})?)\s*元", note)
        if not match:
            return None, notes
        amounts.add(number(match[1]))
    return (next(iter(amounts)) if len(amounts) == 1 else None if amounts else Decimal(0)), notes


def quotes_from_nodes(nodes, vehicle=None, details=False):
    nodes = selected_nodes(nodes)
    quotes = []
    extra_fee, fee_notes = additional_road_fee(nodes)
    if extra_fee is None:
        return quotes  # Never describe an unknown total as within a hard budget.
    for index, node in enumerate(nodes):
        if not visible(node) or not node["value"]:
            continue
        ancestor = index
        selectable = True
        while ancestor is not None:
            if nodes[ancestor].get("enabled", "true") == "false":
                selectable = False
                break
            ancestor = nodes[ancestor]["parent"]
        if not selectable:
            continue
        text = node["value"]
        resource = node.get("resource-id", "").lower()
        if any(word in text + resource for word in
               ("优惠券", "余额", "起步价", "原价", "coupon", "original", "wallet", "balance", "old_price",
                "里程费", "时长费", "服务费", "base_fare", "distance_fee", "time_fee", "extra_fee")):
            continue
        price_id = re.search(r"price|fare|estimate|amount", resource) or resource_id(node) == "tv_fee_msg"
        is_price = price_id or any(word in text for word in ("预估", "预计车费", "预计费用"))
        if not is_price:
            continue
        if not price_id and not re.search(r"[¥￥元]", text):
            continue
        # Accept a full amount/range, never a price embedded in an order button.
        match = re.fullmatch(
            r"(?:(?:(?:预估|预计)(?:费用|车费)?|一口价)\s*[:：]?\s*)?(?:约\s*)?[¥￥]?\s*(\d+(?:\.\d{1,2})?)"
            r"(?:\s*[-~～至]\s*(\d+(?:\.\d{1,2})?))?\s*元?", text
        )
        if not match:
            continue
        parent = node["parent"]
        card = None
        card_nodes = []
        for _ in range(3):
            if parent is None:
                break
            group = descendants(nodes, parent)
            names = {n["value"] for n in group if (
                         resource_id(n) == "tv_car_intro_msg" or any(v in n["value"] for v in VEHICLES))
                     and len(n["value"]) <= 24
                     and not re.search(r"\d|元|预估|起步", n["value"])
                     and not any(b in n["value"] for b in BLOCKED_BUTTONS)}
            if len(names) == 1:
                card = next(iter(names))
                card_nodes = group
                break
            if len(names) > 1:
                break
            parent = nodes[parent]["parent"]
        if not card or (vehicle and normalized(card) != normalized(vehicle)):
            continue
        low, high = number(match[1]), number(match[2] or match[1])
        if high < low:
            continue
        if extra_fee:
            low, high = low + extra_fee, high + extra_fee
        if high > 1000000:
            continue
        quote = {"vehicle": card, "min_yuan": str(low), "max_yuan": str(high), "page_text": text}
        if details:
            conditions = sorted({n["value"] for n in card_nodes if n["value"] and visible(n)
                and n["value"] not in {card, text} and len(n["value"]) <= 150})[:20]
            if any(resource_id(n) == "tv_car_intro_msg" for n in card_nodes):
                conditions = sorted({n["value"] for n in card_nodes if n["value"] and visible(n)
                    and n["value"] not in {card, text, "已选中", "未选中", "选中"}
                    and resource_id(n) not in {"right_container", "tv_fee_msg", "tv_eta", "iv_fee_detail"}
                    and not re.fullmatch(r"(?:已优惠|最高优惠|重逢-?)\s*[¥￥]?\s*\d+(?:\.\d+)?", n["value"])
                    and len(n["value"]) <= 150})
            if extra_fee:
                conditions = [f"需另付高速路桥费约{extra_fee}元"] + conditions
                quote["page_text"] += "；附加费原文：" + "；".join(fee_notes)
            conditions = conditions[:20]
            quote["conditions"] = conditions
            quote["service_key"] = hashlib.sha256(json.dumps([normalized(card), sorted(map(normalized, conditions))],
                ensure_ascii=False).encode()).hexdigest()[:24]
        quotes.append(quote)
    return quotes


@dataclass
class GuardDecision:
    status: str
    message: str
    feedback: dict | None = None


class RidePreviewGuard:
    def __init__(self, task_file, result_file, device_id, ui_reader=None, place_assessor=None):
        self.task_file, self.result_file = Path(task_file), Path(result_file)
        if self.task_file.resolve() == self.result_file.resolve():
            raise ValueError("行程输入与结果文件不能相同")
        raw = self.task_file.read_bytes()
        self.task = json.loads(raw)
        if (self.task.get("schema_version") != 1 or not self.task.get("task_id")
                or self.task.get("device_id") != device_id):
            raise ValueError("行程文件格式或设备不匹配")
        self.requirement = self.task["requirement"]
        if not isinstance(self.requirement, dict):
            raise ValueError("行程需求必须是对象")
        for key in ("departure", "destination"):
            place = self.requirement.get(key)
            if (not isinstance(place, dict) or not isinstance(place.get("name"), str)
                    or not place["name"].strip()
                    or (place.get("address") is not None and not isinstance(place["address"], str))):
                raise ValueError(f"缺少行程字段：{key}")
        if (not isinstance(self.requirement.get("departure_time"), str)
                or not self.requirement["departure_time"].strip()):
            raise ValueError("缺少出发时间")
        self.created_at = datetime.fromisoformat(self.task["created_at"])
        if self.created_at.tzinfo is None:
            raise ValueError("行程时间必须带时区")
        if self.requirement.get("max_price_yuan") is not None:
            number(self.requirement["max_price_yuan"])
        self.request_hash = hashlib.sha256(raw).hexdigest()
        self.device_id = device_id
        # Replays must never query a connected phone for window state.
        self._keyboard_reader = _read_keyboard if ui_reader is None else None
        self.ui_reader = ui_reader or (
            lambda device: read_ui(device, diagnostic_dir=self.result_file.parent / "ui_read_errors"))
        self.prepared = False
        self.finish_attempts = self.sequence = 0
        self.page_type, self.active_field = "unknown", None
        self.pending_selection, self.selection_feedback = None, ""
        # Only a checked Tap followed by a successful dispatch and a page
        # transition can support a shortened label. Never use it as a full match.
        self.selection_progress = {}
        self._candidate_tap = None
        self._declined_stop = None
        self._resumed_entrance_field = None
        self._confirmed_entrance_fields = set()
        self.rejections = 0
        self._action_id = self._awaiting_page = None
        self.nodes, self.last_evidence, self.report = [], None, None
        self.device_pickup = None
        self.interactive = self.task.get("interactive") is True
        self.confirm_quotes = self.interactive and self.task.get("quote_confirmation_required") is True
        self.quote_scan_limit = self.task.get("quote_scan_max_steps", 3)
        if type(self.quote_scan_limit) is not int or not 1 <= self.quote_scan_limit <= 6:
            raise ValueError("报价比较步数无效")
        self.quote_scan = {"steps": 0, "complete": False, "pending": False, "last_signature": None,
                           "route_key": None, "observations": [], "quotes": {}, "reason": ""}
        self.quote_acceptance = None
        self.quote_scan_hint = ""
        self.assess_places = self.interactive and self.task.get("place_assessment") is True
        self.place_assessor = place_assessor
        self.place_assessments, self.place_rounds, self.place_searches = {}, {}, {}
        self.pending_place_question = None
        self.searching_cheaper = False
        self.search_actions = 0
        self.budget_history = []
        self.resume_notice = ""
        self.result_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.task.get("resume"):
            self._restore_pause(self.task["resume"])
        self.write_result("unverified", "新行程尚未完成页面核验")

    def _restore_pause(self, resume):
        """A resume may only apply the confirmed answer to its own checkpoint."""
        if not self.interactive or resume.get("confirmed") is not True:
            raise ValueError("恢复执行需要明确确认的用户决定")
        task_path, result_path = Path(resume["task_file"]).resolve(), Path(resume["result_file"]).resolve()
        current = self.task_file.resolve().parent
        if (task_path.parent != result_path.parent or task_path.parent == current
                or task_path.parent.parent != current.parent):
            raise ValueError("恢复记录不在本次运行目录中")
        raw = result_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != resume["result_sha256"]:
            raise ValueError("暂停记录已经改变")
        previous = json.loads(raw)
        task_raw = task_path.read_bytes()
        old_task = json.loads(task_raw)
        if (previous.get("status") != "needs_user_input" or previous.get("prepared") is not True
                or previous.get("task_id") != old_task.get("task_id")
                or previous.get("request_sha256") != hashlib.sha256(task_raw).hexdigest()
                or old_task.get("session_id") != self.task.get("session_id")
                or previous.get("session_id") != self.task.get("session_id")
                or old_task.get("device_id") != self.device_id
                or old_task.get("created_at") != self.task.get("created_at")
                or old_task.get("segment_index", -2) + 1 != self.task.get("segment_index")):
            raise ValueError("恢复记录不属于同一设备、会话或相邻执行段")
        question, answer = previous["question"], resume["answer"]
        if question["id"] != resume["question_id"]:
            raise ValueError("用户回答不属于该暂停问题")
        expected = copy.deepcopy(old_task["requirement"])
        action = answer.get("action")
        if (old_task.get("place_assessment") != self.task.get("place_assessment")
                or old_task.get("quote_confirmation_required") != self.task.get("quote_confirmation_required")
                or old_task.get("quote_scan_max_steps", 3) != self.task.get("quote_scan_max_steps", 3)):
            raise ValueError("恢复不能改变地点判断配置")
        if question["kind"] == "quote" and action in {"accept_quote", "change_budget"}:
            required_checks = ["quote_page", "quote", "quote_comparison"]
            if question.get("route_verified", True):
                required_checks += ["departure", "destination", "departure_time"]
            if (not self.confirm_quotes or not answer.get("evidence") or not previous.get("quote_comparison", {}).get("complete")
                    or question.get("quote") != previous.get("quote")
                    or not all(previous.get("checks", {}).get(k) is True for k in required_checks)):
                raise ValueError("报价回答缺少核实过的比较及页面记录")
            self.quote_scan = copy.deepcopy(previous["quote_comparison"])
            if action == "accept_quote":
                self.quote_acceptance = {"question_id": question["id"], "requirement_version": old_task["requirement_version"],
                    "quote": copy.deepcopy(previous["quote"]), "evidence": answer["evidence"],
                    "route_key": self.quote_scan["route_key"], "result_sha256": resume["result_sha256"]}
            else:
                value = answer.get("new_budget")
                if not isinstance(value, str) or not 0 < number(value) <= 10000:
                    raise ValueError("新预算无效")
                expected["max_price_yuan"] = value
            self.resume_notice = "已收到报价决定，先重新核对当前路线、服务和金额；不得叫车。"
        elif question["kind"] == "place_detail":
            field = question["field"]
            if field not in {"departure", "destination"} or not self.assess_places:
                raise ValueError("地点问题字段或配置无效")
            hint = {"detail": None, "option": None, "use_app_position": False}
            if action == "choose":
                option = next((o for o in question["options"] if o["id"] == answer.get("option_id")), None)
                if not option or question["mode"] != "choose":
                    raise ValueError("地点选项不属于本次页面")
                hint.update(detail=option["name"], option=option)
            elif action == "provide_place_detail":
                detail, evidence = answer.get("place_detail"), answer.get("evidence", "")
                if not isinstance(detail, str) or not 2 <= len(detail.strip()) <= 300 or detail not in evidence:
                    raise ValueError("地点线索缺少用户原话")
                hint["detail"] = detail
                current = question.get("current_place") or {}
                if current.get("id") == "suggested_stop":
                    self._declined_stop = (field, current["name"])
            elif action == "confirm_place":
                option = question.get("current_place")
                if question.get("mode") != "confirm" or not option:
                    raise ValueError("本次问题不能确认当前位置")
                hint.update(detail=option["name"], option=option)
            elif action == "use_app_position":
                hint["use_app_position"] = True
            else:
                raise ValueError("回答不能恢复地点问题")
            expected.setdefault("place_hints", {})[field] = hint
            if "place_details" in expected:
                expected["place_details"].pop(field, None)
                if not expected["place_details"]:
                    expected.pop("place_details")
            self.resume_notice = (f"用户已补充本次{field}位置要求：{json.dumps(hint, ensure_ascii=False)}。"
                                  "原地点保持不变。先重新读取页面，匹配选项仍在时重新定位，"
                                  "否则再搜索；禁止使用旧坐标。页面已推进后不因地点显示不全重选。")
        elif question["kind"] == "entrance" and action == "choose":
            option = next((o for o in question["options"] if o["id"] == answer.get("option_id")), None)
            if not option:
                raise ValueError("入口选择不属于原页面选项")
            expected.setdefault("place_details", {})[question["field"]] = option
            self.resume_notice = "用户已确认具体入口：" + option["name"] + "。重新定位该选项，禁止使用旧坐标。"
        elif question["kind"] == "budget" and action in {"change_budget", "keep_budget"}:
            if action == "change_budget":
                value = answer.get("new_budget")
                if not isinstance(value, str) or not 0 < number(value) <= 10000:
                    raise ValueError("新预算无效")
                expected["max_price_yuan"] = value
            self.searching_cheaper = number(previous["quote"]["max_yuan"]) > number(expected["max_price_yuan"])
            self.resume_notice = ("用户保持或调整后的预算仍低于已见报价，请检查其他实际可选报价。"
                                  if self.searching_cheaper else "用户已确认新预算，请重新读取当前报价再核验。")
        else:
            raise ValueError("用户决定不能用于恢复该问题")
        if expected != self.requirement:
            raise ValueError("恢复任务擅自改变了本次用户未确认的需求")
        old_version = old_task["requirement_version"]
        if self.task["requirement_version"] != old_version + (action not in {"keep_budget", "accept_quote"}):
            raise ValueError("恢复需求版本不匹配")
        self.budget_history = list(previous.get("budget_history", []))[-7:]
        if question["kind"] == "budget":
            self.budget_history.append({"quote": previous["quote"], "answer": action})
        self.prepared = True
        # Keep this journey's evidenced pickup anchor, not a generic GPS label.
        # The actual selected pickup is still read and compared on the new page.
        self.device_pickup = copy.deepcopy(previous.get("device_pickup"))
        self.place_assessments = copy.deepcopy(previous.get("place_assessments", {}))
        self.place_rounds = copy.deepcopy(previous.get("place_rounds", {}))
        self.place_searches = copy.deepcopy(previous.get("place_searches", {}))
        self._confirmed_entrance_fields = {
            field for field in previous.get("confirmed_entrance_fields", [])
            if field in {"departure", "destination"}
        }
        for field, record in previous.get("selection_progress", {}).items():
            if field in {"departure", "destination"} and record.get("target") == self._selection_target(field):
                self.selection_progress[field] = record
        if question["kind"] in {"place_detail", "entrance"}:
            self.selection_progress.pop(question["field"], None)
            self._confirmed_entrance_fields.discard(question["field"])
        if question["kind"] == "place_detail" and question["field"] == "departure":
            context = self.place_assessments.get("departure", {}).get("context", {})
            selection = previous.get("pending_selection") or {}
            if (selection.get("field") == "departure" and selection.get("candidate_text")
                    and context.get("selection_source") == "matched_departure_candidate"
                    and context.get("selected_candidate") == selection.get("candidate_text")
                    and context.get("current_place") == question.get("current_place")):
                self.pending_selection = copy.deepcopy(selection)
                if (question.get("mode") == "confirm" and question.get("current_place")
                        and action in {"confirm_place", "use_app_position"}
                        and isinstance(answer.get("evidence"), str) and answer["evidence"].strip()):
                    # This is user consent to an actual App point after a
                    # matched POI click, not a model-inferred name alias/GPS.
                    option = copy.deepcopy(question["current_place"])
                    self.device_pickup = {"source": "user_confirmed_app_pickup", "value": option["name"],
                        "option": option, "requested_place": copy.deepcopy(self.requirement["departure"]),
                        "evidence": copy.deepcopy(previous["evidence"]), "task_id": old_task["task_id"]}
        if question["kind"] == "place_detail":
            self.place_assessments.pop(question["field"], None)
            self.place_searches.pop(question["field"], None)
        if (question["kind"] in {"place_detail", "entrance"}
                and previous.get("page_type") == "selection"
                and previous.get("editing_field") == question["field"]):
            # The native search box has no origin/destination label. Preserve
            # the checkpoint's field, but always read the new page/coordinates.
            self.active_field = question["field"]
            if question["kind"] == "place_detail" and action == "choose":
                self._resumed_entrance_field = question["field"]

    def write_result(self, status, message, **details):
        self.report = {
            "schema_version": 1, "task_id": self.task["task_id"],
            "request_sha256": self.request_hash, "status": status,
            "message": message, "prepared": self.prepared,
            "page_type": self.page_type, "editing_field": self.active_field,
            "pending_selection": self.pending_selection,
            "selection_progress": copy.deepcopy(self.selection_progress),
            "updated_at": datetime.now(CN_TZ).isoformat(),
            "evidence": self.last_evidence, "device_pickup": self.device_pickup, **details,
        }
        if self.interactive:
            self.report.update(session_id=self.task["session_id"], segment_index=self.task["segment_index"],
                               requirement_version=self.task["requirement_version"], budget_history=self.budget_history)
        if self.assess_places:
            self.report.update(place_assessments=self.place_assessments, place_rounds=self.place_rounds,
                               place_searches=self.place_searches)
        if self.confirm_quotes:
            self.report.update(quote_confirmation_required=True, quote_comparison=self.quote_scan,
                               quote_acceptance=self.quote_acceptance)
            self.report.setdefault("quote_accepted", False)
        if self._confirmed_entrance_fields:
            self.report["confirmed_entrance_fields"] = sorted(self._confirmed_entrance_fields)
        temporary = self.result_file.with_name(self.result_file.name + ".tmp")
        temporary.write_text(json.dumps(self.report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.result_file)

    def fail(self, message):
        if not self.report or self.report["status"] not in {"verified", "price_confirmed", "unavailable", "needs_user_input"}:
            details = {k: self.report[k] for k in ("checks", "observed")
                       if self.report and k in self.report}
            self.write_result("unverified", message, **details)

    def observe(self, screenshot, current_app, require_didi=True, device_factory=None, stable=False):
        self.sequence += 1
        stem = f"observation_{self.sequence:04d}"
        folder = self.result_file.parent
        self.last_evidence = {"captured_at": datetime.now(CN_TZ).isoformat()}
        xml = self.ui_reader(self.device_id)
        (folder / f"{stem}.xml").write_text(xml, encoding="utf-8")
        self.last_evidence["ui_xml"] = f"{stem}.xml"
        # UI dumps can take seconds. Capture the model's image after the dump,
        # rather than feeding it a splash screen from before the page loaded.
        if device_factory is not None:
            screenshot = device_factory.get_screenshot(self.device_id)
            current_app = device_factory.get_current_app(self.device_id)
        self.last_screenshot, self.last_app = screenshot, current_app
        image = base64.b64decode(screenshot.base64_data, validate=True)
        if getattr(screenshot, "is_sensitive", False):
            raise ValueError("页面截图不可用于核验")
        with Image.open(io.BytesIO(image)) as picture:
            if all(high == 0 for low, high in picture.convert("RGB").getextrema()):
                raise ValueError("页面截图为空，不能核验")
        (folder / f"{stem}.png").write_bytes(image)
        self.last_evidence.update({
            "screenshot": f"{stem}.png", "screenshot_sha256": hashlib.sha256(image).hexdigest(),
            "captured_at": datetime.now(CN_TZ).isoformat(), "current_app": current_app,
        })
        self.nodes = nodes_from_xml(xml)
        if stable:
            after = self.ui_reader(self.device_id)
            (folder / f"{stem}_after.xml").write_text(after, encoding="utf-8")
            self.last_evidence["ui_after_xml"] = f"{stem}_after.xml"
            after_nodes = nodes_from_xml(after)
            if (fields_from_nodes(self.nodes) != fields_from_nodes(after_nodes)
                    or quotes_from_nodes(self.nodes) != quotes_from_nodes(after_nodes)
                    or page_kind(self.nodes) != page_kind(after_nodes)):
                raise ValueError("截图前后行程或报价发生变化，不能作为稳定结果")
            self.nodes = after_nodes
        self.page_type = page_kind(self.nodes)
        if require_didi and (current_app != "滴滴出行"
                             or not any(visible(n) and n["value"] for n in self.nodes)):
            raise ValueError("当前未读取到滴滴可见页面")
        if (not self.prepared and current_app == "滴滴出行"
                and any(visible(n) and n["value"] for n in self.nodes)):
            # Retain the checkpoint/result field for caller compatibility. It
            # means a readable Didi page, not proof of visiting a fresh home.
            self.prepared = True
            self.write_result("unverified", "已读取滴滴当前页面，等待本次需求和报价核验")
        if current_app == "滴滴出行" and self.page_type != "selection":
            if self._keep_app_pickup():
                # Preserve the first concrete selected App point; this is not
                # proof of GPS accuracy. Never derive it from search/history.
                concrete = fields_from_nodes(self.nodes)["departure"]
                if (not self.device_pickup and concrete
                        and normalized(concrete) not in {"当前位置", "定位中"}):
                    self.device_pickup = {"value": concrete, "evidence": dict(self.last_evidence),
                        "task_id": self.task["task_id"], "source": "app_current_pickup"}
            for node in selected_nodes(self.nodes):
                if visible(node):
                    match = re.fullmatch(r"当前定位\s*[:：]\s*(.+)", node["value"])
                    resource = node.get("resource-id", "").split("/")[-1]
                    concrete = match[1] if match else (
                        node["value"] if resource in {"current_location_address", "gps_address"} else None
                    )
                    if concrete and normalized(concrete) not in {"当前位置", "定位中"}:
                        if self._keep_app_pickup() and self.device_pickup:
                            continue
                        if (self.device_pickup and self.device_pickup.get("source") == "user_confirmed_app_pickup"
                                and self.device_pickup.get("requested_place") == self.requirement["departure"]):
                            continue
                        self.device_pickup = {"value": concrete, "evidence": dict(self.last_evidence),
                                              "task_id": self.task["task_id"]}
        focus = editing_field(self.nodes)
        if focus:
            self.active_field = focus
        if current_app == "滴滴出行":
            self._observe_selection()
            if self._awaiting_page:
                self._outcome(self._awaiting_page, "observed", evidence=self.last_evidence)
                self._awaiting_page = None
        return [n["value"] for n in self.nodes if visible(n) and n["value"]]

    def _selection_target(self, field):
        return [self.requirement[field], self.requirement.get("place_details", {}).get(field),
                self.requirement.get("place_hints", {}).get(field)]

    def _outcome(self, action_id, stage, **details):
        # Keep dispatch and observation receipts separate from the original decision.
        try:
            with (self.result_file.parent / "action_results.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(dict(action_id=action_id, stage=stage, **details),
                                     ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"[GUI] 动作结果未记录（{type(exc).__name__}）")

    def after_action(self, action, result):
        """Bind only this dispatch to the candidate validated immediately before it."""
        if self._action_id and action.get("action") == "Tap":
            self._outcome(self._action_id, "dispatch", success=bool(result.success))
            self._awaiting_page = self._action_id if result.success else None
            self._action_id = None
        candidate, self._candidate_tap = self._candidate_tap, None
        if candidate is None:
            return
        field = candidate["field"]
        self.selection_progress.pop(field, None)
        self.quote_acceptance = None
        if not result.success or action.get("action") != "Tap" or action.get("element") != candidate["element"]:
            self.pending_selection, self.selection_feedback = None, ""
            return
        if candidate.get("confirmed_entrance"):
            self._confirmed_entrance_fields.add(field)
        candidate.update(target=copy.deepcopy(self._selection_target(field)),
                         task_id=self.task["task_id"], tap_xml=self.last_evidence["ui_xml"],
                         from_page=self.page_type)

    def _compatible_label(self, field, value):
        """Accept omitted detail, never extra text such as a different gate or address."""
        if not value:
            return True
        if field == "departure":
            value = pickup_name(re.sub(r"^滴滴出行\s+(?=从)", "", value))
        seen = normalized(value)
        parent, detail, hint = self._selection_target(field)
        option = (hint or {}).get("option") or detail or {}
        name = normalized(parent["name"])
        specific = normalized(option.get("name") or (hint or {}).get("detail"))
        address = normalized(option.get("address") or parent.get("address"))
        names = {name}
        if option.get("id") == "suggested_stop":
            names = {specific}
            address = ""
        elif specific:
            if specific.startswith(name):
                names.add(specific)
                specific = specific[len(name):].lstrip("-")
            if specific:
                names.update({name + specific, name + "-" + specific})
        if address:
            names.update({n + address for n in names})
        if "..." in seen:
            # NFKC normalises both “…” and “...” to three dots. Check any
            # visible suffix too, so “园区…南门” cannot hide a changed gate.
            prefix, suffix = re.split(r"\.{3,}", seen, maxsplit=1)
            gate = suffix.lstrip("-—")
            if gate and ENTRANCE_SUFFIX.fullmatch(gate) and specific and not detail_in_text(gate, specific):
                return False
            return bool(prefix or suffix) and any(
                n.startswith(prefix) and n.endswith(suffix) and len(n) >= len(prefix) + len(suffix)
                for n in names)
        return seen in names

    def _has_progress(self, field, value):
        record = self.selection_progress.get(field)
        return bool(record and record["target"] == self._selection_target(field)
                    and self._compatible_label(field, value))

    def _observe_selection(self):
        selection = self.pending_selection
        ambiguous = set()
        if self.page_type == "selection":
            if selection and selection.get("target"):
                self.selection_feedback = "当前仍在选择页，请观察是否需要确认位置，不要重复点击同一候选。"
            # Some native layouts switch directly to destination search. Only
            # the selected pickup label is evidence, never the search results.
            pickup = selected_pickup(self.nodes) if self.active_field == "destination" else None
            if not pickup:
                return
            fields = {"departure": pickup}
        elif self.page_type in {"home", "form", "quote"}:
            fields = fields_from_nodes(self.nodes, ambiguous=ambiguous)
        else:
            return
        for field, record in list(self.selection_progress.items()):
            if field not in fields:
                continue
            value = fields[field]
            reset = self.page_type == "home" and field == "destination" and not value
            if (reset or field in ambiguous or record["target"] != self._selection_target(field)
                    or not (self._compatible_label(field, value) or self.place_matches(field, value))):
                del self.selection_progress[field]
                self._confirmed_entrance_fields.discard(field)
                self.quote_acceptance = None
        if not selection or selection["field"] not in fields:
            return
        field = selection["field"]
        value = fields[field]
        if self.page_type == "selection" and not (self.requirement.get("place_hints", {}).get(field)
                                                  or self.requirement.get("place_details", {}).get(field)):
            return  # Let the existing pickup interaction assess an App suggestion.
        matches = self.place_matches(field, value)
        # A destination tap returning to an empty home search is not progress.
        advanced = (self.page_type in {"form", "quote"} or bool(value)) and (
            selection.get("from_page") == "selection" or self.page_type != selection.get("from_page"))
        if field in ambiguous or (self.page_type == "home" and not value):
            selection.pop("target", None)
        if (selection.get("target") == self._selection_target(field) and advanced
                and (matches or self._compatible_label(field, value))):
            self.selection_progress[field] = {**selection, "next_xml": self.last_evidence["ui_xml"]}
            self.resume_notice = ""
        if matches or self._has_progress(field, value):
            self.pending_selection, self.selection_feedback = None, ""
        else:
            label = "起点" if field == "departure" else "终点"
            self.selection_feedback = f"点击后的实际{label}尚未核实。"
            if self._compatible_label(field, value):
                self.selection_feedback += "请先查看当前页面或行程详情，不要重复点击。"
            else:
                selection.pop("target", None)
                self.selection_feedback += f"页面显示“{value}”，请只修正{label}，保留其他正确内容。"

    def place_matches(self, field, value):
        if field == "departure" and self._confirmed_app_pickup_matches(value):
            return True
        hint = self.requirement.get("place_hints", {}).get(field)
        if hint and not hint.get("use_app_position"):
            option = hint.get("option")
            if option and option.get("id") == "suggested_stop":
                return bool(value and normalized(value) == normalized(option["name"]))
            if not self._parent_anchor(field, value):
                return False
            if option:
                if not option.get("address"):
                    return detail_in_text(option["name"], value)
                expanded = {**option, "name": self.requirement[field]["name"] + option["name"]}
                if place_matches(option, value) or place_matches(expanded, value):
                    return True
                parent = (self.device_pickup["value"] if field == "departure"
                          and self.requirement[field].get("location_type") == "device" and self.device_pickup
                          else self.requirement[field]["name"])
                parent, option_name = normalized(parent), normalized(option["name"])
                if option_name.startswith(parent + "-"):
                    # Native cards expose parent and child separately; the
                    # selected field may omit their display separator.
                    joined = {**option, "name": parent + option_name[len(parent) + 1:]}
                    return place_matches(joined, value)
                return False
            return detail_in_text(hint.get("detail"), value)
        detail = self.requirement.get("place_details", {}).get(field)
        expected = detail or self.requirement[field]
        if detail and ENTRANCE_SUFFIX.fullmatch(normalized(detail["name"])):
            # A picker can say “南门” while the selected field says “学校南门”.
            # The bare option was already tied to the exact focused parent query.
            parent = self.requirement[field]["name"]
            if field == "departure" and self.requirement[field].get("location_type") == "device" and self.device_pickup:
                parent = self.device_pickup["value"]
            expanded = {"name": parent + detail["name"], "address": detail["address"]}
            return place_matches(expected, value) or place_matches(expanded, value)
        if field == "departure" and (expected.get("location_type") == "device" or expected.get("name") == "当前位置"):
            return bool(self.device_pickup and normalized(value) == normalized(self.device_pickup["value"]))
        return place_matches(expected, value)

    def _confirmed_app_pickup_matches(self, value):
        proof = self.device_pickup or {}
        hint = self.requirement.get("place_hints", {}).get("departure", {})
        return bool(value and proof.get("source") == "user_confirmed_app_pickup"
                    and proof.get("requested_place") == self.requirement["departure"]
                    and (hint.get("use_app_position") or (proof.get("option") and hint.get("option") == proof["option"]))
                    and normalized(pickup_name(value)) == normalized(proof["value"]))

    def _parent_anchor(self, field, value):
        if field == "departure" and self._confirmed_app_pickup_matches(value):
            return True
        parent = self.requirement[field]
        if parent.get("location_type") == "device" or parent["name"] == "当前位置":
            hint = self.requirement.get("place_hints", {}).get(field, {})
            option = hint.get("option")
            if option and not hint.get("use_app_position") and normalized(value).startswith(normalized(option["name"])):
                return True  # User chose this actual App point; not inferred GPS.
            parent = self.device_pickup or {}
            name = parent.get("value", "")
        else:
            name = parent["name"]
        return bool(name and value and "…" not in value and "..." not in value
                    and normalized(name) in normalized(value))

    def _stop_change_pause(self, field, name):
        if not name or not self.assess_places:
            raise ValueError("滴滴提示更换接送点，无法核实替代位置，未确认更换")
        option = {"id": "suggested_stop", "name": name, "address": ""}
        hint = self.requirement.get("place_hints", {}).get(field, {})
        if hint.get("option") == option:
            self.selection_feedback = f"用户已接受替代点“{name}”，请确认当前地图位置。"
            return None
        self.selection_progress.pop(field, None)
        self._confirmed_entrance_fields.discard(field)
        self.pending_selection, self.selection_feedback = None, ""
        self.quote_acceptance = None
        role = "上车" if field == "departure" else "下车"
        text = f"滴滴提示需要调整{role}点，是否接受在“{name}”{role}？"
        self.place_assessments[field] = {
            "source": "suggested_stop", "evidence": dict(self.last_evidence),
            "context": {"field": field, "current_place": option, "candidates": []},
            "decision": {"need_clarification": True, "mode": "confirm", "option_ids": []},
        }
        return self.pause_question("place_detail", field, text, mode="confirm", current_place=option)

    def _place_pause(self):
        change = suggested_stop(self.nodes)
        if change:
            if change == self._declined_stop:
                self.selection_feedback = "用户已另选位置，请返回修改对应地点，不要确认当前替代点。"
                return None
            return self._stop_change_pause(*change)
        self._declined_stop = None
        if not self.assess_places:
            return None
        from phone_agent.place_assessor import PlaceAssessor, validate_decision
        selected = fields_from_nodes(self.nodes)
        for field in ("departure", "destination"):
            if field == "departure" and self._keep_app_pickup():
                current = selected[field] if self.page_type != "selection" else None
                self.place_assessments[field] = {
                    "key": "keep_app_pickup", "source": "app_current_pickup_policy",
                    "decision": {"need_clarification": False, "reason": "保留 App 当前上车点，不主动细化起点",
                                 "question": None, "mode": None, "option_ids": []},
                    "context": {"field": field, "requested_place": self.requirement[field],
                                "user_detail": None, "query": None, "candidates": [],
                                "current_place": {"id": "selected", "name": current, "address": ""} if current else None},
                    "evidence": dict(self.last_evidence)}
                continue
            current = selected[field] if self.page_type != "selection" else None
            if (self.page_type in {"home", "form", "quote"} and self._has_progress(field, current)
                    and not self.place_matches(field, current)
                    and (self.requirement.get("place_hints", {}).get(field)
                         or self.requirement.get("place_details", {}).get(field)
                         or self.place_assessments.get(field, {}).get("decision", {}).get("need_clarification") is False)):
                # A shorter label doesn't reopen a question the user answered.
                continue
            options, query = [], None
            after_selection = (field == "departure" and self.pending_selection
                               and self.pending_selection.get("field") == "departure"
                               and self.pending_selection.get("candidate_text") and selected_pickup(self.nodes))
            if after_selection:
                # A destination placeholder may classify this page as selection;
                # its already selected pickup still needs a separate decision.
                current = after_selection
            elif field == "departure" and pickup_confirmation_page(self.nodes):
                current = pickup_current(self.nodes)
                options = visible_place_options(self.nodes, self.requirement[field])
                if not options and not (self._parent_anchor(field, current) or (
                        current and self.requirement[field].get("location_type") == "device")):
                    continue
            elif self.page_type == "selection":
                if self.active_field != field:
                    continue
                inputs = [n["value"] for n in self.nodes if visible(n) and editable(n)
                          and n.get("focused") == "true"
                          and (field_role(n) == field or (
                              field_role(n) is None and (resource_id(n) == "way_point_edit_search_address"
                                  or (resource_id(n) == "poi_select_edit_search_address"
                                      and editing_field(self.nodes) == "departure"))))]
                if len(inputs) != 1:
                    continue
                query = inputs[0]
                if normalized(query) in {"", "搜索", "搜索地点", *SEARCH_HEADINGS,
                                          *(normalized(p) for p in PLACEHOLDERS)}:
                    continue  # Empty search/history is not a search for this trip.
                hint = self.requirement.get("place_hints", {}).get(field, {})
                detail = hint.get("detail")
                expected = self.requirement[field]
                if field == "departure" and expected.get("location_type") == "device" and self.device_pickup:
                    expected = {"name": self.device_pickup["value"]}
                matching_card = any(candidate_matches(expected, native_poi_row(card))
                                    for card in native_poi_cards(self.nodes))
                if not (self._parent_anchor(field, query) or (detail and detail_in_text(detail, query))
                        or matching_card):
                    continue  # An unrelated history/search panel is not the trip.
                options = visible_place_options(self.nodes, expected=expected)
                if not options:
                    continue  # Loading/empty UI needs inspection, not an invented question.
            elif not (self._parent_anchor(field, current) or self.place_matches(field, current)):
                continue
            context = {"field": field, "requested_place": self.requirement[field],
                       "user_detail": self.requirement.get("place_hints", {}).get(field),
                       "current_place": {"id": "selected", "name": current, "address": ""} if current else None,
                       "query": query, "candidates": options}
            if after_selection:
                context.update(selection_source="matched_departure_candidate",
                               selected_candidate=copy.deepcopy(self.pending_selection["candidate_text"]))
            key_context = {**context, "candidates": sorted(options, key=lambda o: o["id"])}
            key = hashlib.sha256(json.dumps(key_context, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            record = self.place_assessments.get(field)
            if record and record.get("key") == key:
                if record["decision"]["need_clarification"]:
                    if self.pending_place_question:
                        self.write_result("needs_user_input", self.pending_place_question["text"], question=self.pending_place_question)
                        return GuardDecision("needs_user_input", self.pending_place_question["text"])
                    raise ValueError("地点问题尚未回答，不能跳过")
                continue
            hint = context["user_detail"]
            matching_options = []
            if hint and not hint.get("use_app_position"):
                for option in options:
                    anchored = self._parent_anchor(field, option["name"]) or self._parent_anchor(field, query)
                    exact = hint.get("option")
                    matches = ((normalized(option["name"]), normalized(option["address"])) ==
                               (normalized(exact["name"]), normalized(exact.get("address")))) if exact else detail_in_text(hint["detail"], option["name"])
                    if anchored and matches:
                        matching_options.append(option)
            # Explicit acceptance of an App point is not model-inferred consent.
            # It still has to pass the original parent/route checks on finish.
            if hint and (hint.get("use_app_position") or (current and self.place_matches(field, current))
                         or len(matching_options) == 1):
                self.place_assessments[field] = {"key": key, "decision": {"need_clarification": False},
                                                 "context": context, "source": "user_decision",
                                                 "evidence": dict(self.last_evidence)}
                continue
            if hint and hint.get("detail"):
                if query and detail_in_text(hint["detail"], query):
                    self.place_searches[field] = hint["detail"]
                elif self.place_searches.get(field) != hint["detail"]:
                    # The resumed screen still shows the OLD query/selection.
                    # Let the GUI search the user's answer before asking again.
                    continue
            if self.place_assessor is None:
                self.place_assessor = PlaceAssessor(self.result_file.parent / "place_assessments")
            try:
                print(f"\n🔎 正在核对{'上车' if field == 'departure' else '下车'}位置……", flush=True)
                decision = validate_decision(self.place_assessor.assess(context), context)
            except Exception as exc:
                self.write_result("unverified", f"地点判断未完成：{type(exc).__name__}")
                raise RuntimeError("地点判断未完成，不能默认跳过") from exc
            record = {"key": key, "decision": decision, "context": context,
                      "source": "model", "evidence": dict(self.last_evidence)}
            if (decision["mode"] == "describe" and query and not hint
                    and not self.requirement.get("place_details", {}).get(field)):
                ids = verified_child_ids(self.nodes, context["requested_place"], options)
                if len(ids) >= 2:
                    record["original_decision"] = decision
                    record["source"] = "verified_children"
                    decision = dict(decision, mode="choose", option_ids=ids,
                                    question="请选择本次接送位置。")
                    record["decision"] = validate_decision(decision, context)
            self.place_assessments[field] = record
            if not decision["need_clarification"]:
                continue
            if self.place_rounds.get(field, 0) >= 2:
                self.write_result("unverified", "本次地点两次补充后仍未落实，已停止重复询问")
                raise RuntimeError(self.report["message"])
            self.place_rounds[field] = self.place_rounds.get(field, 0) + 1
            choices = [o for ident in decision["option_ids"] for o in options if o["id"] == ident]
            role = "上车" if field == "departure" else "下车"
            parent = self.requirement[field]["name"]
            if decision["mode"] == "choose":
                text = f"页面上有几个与“{parent}”相关的{role}位置，请您选择。"
            elif decision["mode"] == "confirm":
                text = f"滴滴当前选的是“{current}”，您希望在这里{role}吗？"
            elif hint and hint.get("detail"):
                text = f"页面暂时还没落实您说的“{hint['detail']}”。您能补充附近的建筑或路口吗？"
            else:
                text = f"您准备在“{parent}”哪个门，或者附近哪个具体位置{role}？"
            result = self.pause_question("place_detail", field, text, options=choices,
                mode=decision["mode"], current_place=context["current_place"])
            self.pending_place_question = self.report["question"]
            return result
        return None

    def _entrance_pause(self):
        if not self.interactive or self.page_type != "selection" or self.active_field not in {"departure", "destination"}:
            return None
        if self.active_field == "departure" and self._keep_app_pickup():
            return None
        detail = self.requirement.get("place_details", {}).get(self.active_field)
        parent = self.requirement[self.active_field]
        if self.active_field == "departure" and parent.get("location_type") == "device" and self.device_pickup:
            parent = {"name": self.device_pickup["value"]}
        options = entrance_options(self.nodes, self.active_field, parent)
        selected_visible = detail and any((o["name"], o["address"]) == (detail["name"], detail["address"]) for o in options)
        if len(options) < 2 or selected_visible:
            return None
        label = "上车点" if self.active_field == "departure" else "到达入口"
        return self.pause_question("entrance", self.active_field,
            f"页面上有多个属于本次地点的{label}，请您选择。", options=options)

    def _has_verified_budget_conflict(self):
        limit = self.requirement.get("max_price_yuan")
        if self.page_type != "quote" or limit is None:
            return False
        fields = fields_from_nodes(self.nodes)
        time_expected = time_key(self.requirement["departure_time"], self.created_at)
        time_seen = time_key(fields["departure_time"], datetime.now(CN_TZ)) if fields["departure_time"] else None
        quotes = quotes_from_nodes(self.nodes, self.requirement.get("vehicle"))
        return bool(time_expected and time_expected == time_seen and quotes
                    and self.place_matches("departure", fields["departure"])
                    and self.place_matches("destination", fields["destination"])
                    and min(number(q["max_yuan"]) for q in quotes) > number(limit))

    def _verified_quote_fields(self):
        if self.page_type != "quote":
            return None
        fields = fields_from_nodes(self.nodes)
        expected = time_key(self.requirement["departure_time"], self.created_at)
        seen = time_key(fields["departure_time"], datetime.now(CN_TZ)) if fields["departure_time"] else None
        if (not expected or expected != seen or not all(self.place_matches(f, fields[f])
                for f in ("departure", "destination"))):
            return None
        return fields

    def _quote_context(self):
        """A visible price can be discussed before every route field is exposed."""
        if self.page_type != "quote":
            return None
        ambiguous = set()
        fields = fields_from_nodes(self.nodes, ambiguous=ambiguous)
        if ambiguous:
            return None
        for field in ("departure", "destination"):
            value = fields[field]
            if self.place_matches(field, value) or self._has_progress(field, value):
                continue
            if field == "departure" and not value and (
                    self._keep_app_pickup() or self._confirmed_app_pickup_matches(
                        (self.device_pickup or {}).get("value"))):
                continue
            return None
        expected = time_key(self.requirement["departure_time"], self.created_at)
        if fields["departure_time"]:
            if not expected or time_key(fields["departure_time"], datetime.now(CN_TZ)) != expected:
                return None
        elif expected != ("now",):
            return None  # Do not present an immediate fare as a verified reservation fare.
        return fields

    def _eligible_quote(self, quote):
        text = quote["vehicle"] + " ".join(c for c in quote.get("conditions", [])
            if not re.fullmatch(r"需另付高速路桥费约\d+(?:\.\d{1,2})?元", c))
        requested = self.requirement.get("vehicle") or ""
        if any(word in text for word in ("拼车", "拼座", "顺风车")) and not (
                requested and normalized(requested) == normalized(quote["vehicle"])):
            return False
        return not any(word in text for word in
            ("会员", "开通", "购买", "另付", "加价", "需领券", "新用户专享", "限新用户"))

    def _quote_scan_targets(self):
        expand, scroll = [], []
        labels = {"更多车型", "更多服务", "全部车型", "全部服务", "展开车型", "展开更多", "查看全部车型", "查看全部服务"}
        for i, node in enumerate(self.nodes):
            if not visible(node) or node.get("enabled", "true") == "false":
                continue
            if node["value"] in labels:
                target = node
                while target.get("clickable") != "true" and target["parent"] is not None:
                    target = self.nodes[target["parent"]]
                if target.get("clickable") == "true" and bounds_of(target):
                    expand.append(target)
            if node.get("scrollable") == "true" and bounds_of(node):
                group = descendants(self.nodes, i)
                values = [n["value"] for n in group if visible(n)]
                if any(v in values for v in ("快车", "特惠快车", "专车", "出租车", "优享", "经济型")) and any(
                        re.search(r"price|fare|estimate", resource_id(n)) or resource_id(n) == "tv_fee_msg" for n in group):
                    scroll.append(node)
        return expand, scroll

    def _record_quote_scan_action(self, action, screenshot):
        if not self.confirm_quotes or self.quote_scan["complete"] or self.page_type != "quote":
            return
        expand, scroll = self._quote_scan_targets()
        name = action.get("action")
        scan = False
        if name == "Tap":
            x, y = action["element"][0] * screenshot.width / 1000, action["element"][1] * screenshot.height / 1000
            scan = any(contains(n, x, y) for n in expand)
        elif name == "Swipe":
            start, end = action.get("start"), action.get("end")
            if start and end:
                scan = any(contains(n, start[0]*screenshot.width/1000, start[1]*screenshot.height/1000)
                    and contains(n, end[0]*screenshot.width/1000, end[1]*screenshot.height/1000) for n in scroll)
        if scan:
            self.quote_scan["steps"] += 1
            self.quote_scan["pending"] = True

    def _review_quotes(self):
        """Read actual prices and bound exploration; arbitrary actions never count."""
        fields = self._quote_context()
        self.quote_scan_hint = ""
        if not fields:
            return [], None
        route_key = hashlib.sha256(json.dumps([self.task["session_id"], fields,
            {f: self.requirement[f] for f in ("departure", "destination", "departure_time")},
            self.requirement.get("vehicle"), self.requirement.get("place_hints", {}),
            self.requirement.get("place_details", {}), self.selection_progress],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if self.quote_scan["route_key"] not in {None, route_key}:
            self.quote_acceptance = None
            self.quote_scan = {"steps": 0, "complete": False, "pending": False, "last_signature": None,
                               "route_key": None, "observations": [], "quotes": {}, "reason": ""}
        self.quote_scan["route_key"] = route_key
        all_quotes = quotes_from_nodes(self.nodes, self.requirement.get("vehicle"), details=True)
        by_key = {}
        for q in all_quotes:
            by_key.setdefault(q["service_key"], set()).add((q["min_yuan"], q["max_yuan"]))
        ambiguous = {key for key, prices in by_key.items() if len(prices) > 1}
        quotes = [q for q in all_quotes if self._eligible_quote(q) and q["service_key"] not in ambiguous]
        for key in ambiguous:
            self.quote_scan["quotes"].pop(key, None)
        if not quotes:
            return [], None
        signature = hashlib.sha256(json.dumps(sorted(all_quotes, key=lambda q: q["service_key"]),
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        scan = self.quote_scan
        expand, scroll = self._quote_scan_targets()
        if any(visible(n) and resource_id(n) == "classify_estimate_recycler" for n in self.nodes):
            scan.update(complete=True, reason="已比较当前实机页面可读报价，范围仅限当前可见服务")
        if scan["pending"]:
            if signature == scan["last_signature"]:
                scan.update(complete=True, reason="检查服务列表后没有读到新的报价内容")
            scan["pending"] = False
        if not expand and not scroll:
            scan.update(complete=True, reason="当前页面没有可识别的更多服务入口或可滚动服务列表")
        if scan["steps"] >= self.quote_scan_limit:
            scan.update(complete=True, reason="已达到本次有限比较步数，仅比较实际读到的报价")
        scan["last_signature"] = signature
        observation = {"signature": signature, "quotes": all_quotes,
            "directory": str(self.result_file.parent), "evidence": dict(self.last_evidence)}
        if not scan["observations"] or scan["observations"][-1]["signature"] != signature:
            scan["observations"].append(observation)
            scan["observations"] = scan["observations"][-12:]
        else:
            scan["observations"][-1] = observation
        visible_keys = {q["service_key"] for q in all_quotes}
        visible_names = {q["vehicle"] for q in all_quotes}
        # A visible service with changed conditions supersedes the old variant;
        # otherwise a stale cheaper variant could force an impossible return.
        for key, old in list(scan["quotes"].items()):
            if old["vehicle"] in visible_names and key not in visible_keys:
                del scan["quotes"][key]
        for q in quotes:
            scan["quotes"][q["service_key"]] = q
        best = min(scan["quotes"].values(), key=lambda q: (number(q["max_yuan"]), number(q["min_yuan"]), q["vehicle"]))
        if not scan["complete"]:
            if expand:
                b = bounds_of(expand[0])
                target = [(b[0]+b[2])*500/self.last_screenshot.width, (b[1]+b[3])*500/self.last_screenshot.height]
                self.quote_scan_hint = f"尚未完成报价比较。请点击实际的更多服务入口，参考坐标{target}，读取展开后的报价。"
            else:
                self.quote_scan_hint = "尚未完成报价比较。请在可滚动的车型服务列表内滑动一次并读取新的服务报价，不能用无关点击代替。"
        elif not any(q == best for q in quotes):
            self.quote_scan_hint = f"先前实际读到{best['vehicle']}预估{best['min_yuan']}～{best['max_yuan']}元；请返回展示该服务并重新读取价格，不能用旧记录结束。"
        return quotes, best

    def _accepted_current_quote(self, quote):
        accepted = self.quote_acceptance
        return bool(accepted and accepted["route_key"] == self.quote_scan["route_key"]
            and accepted["quote"]["service_key"] == quote["service_key"]
            and number(quote["max_yuan"]) <= number(accepted["quote"]["max_yuan"]))

    def _quote_pause(self, quote, checks, fields, quotes):
        limit = self.requirement.get("max_price_yuan")
        within = number(quote["max_yuan"]) <= number(limit) if limit is not None else None
        amount = quote["min_yuan"] if quote["min_yuan"] == quote["max_yuan"] else quote["min_yuan"] + "～" + quote["max_yuan"]
        overlap = any(q["service_key"] != quote["service_key"]
            and number(q["min_yuan"]) < number(quote["max_yuan"])
            and number(quote["min_yuan"]) < number(q["max_yuan"]) for q in self.quote_scan["quotes"].values())
        prefix = "已查看的报价区间有重叠，按较低预估上限推荐" if overlap else "当前查看到的符合要求的较低方案是"
        text = f"{prefix}{quote['vehicle']}，预估{amount}元。"
        for condition in quote.get("conditions", []):
            fee = re.fullmatch(r"需另付高速路桥费约(\d+(?:\.\d{1,2})?)元", condition)
            if fee:
                base_low = number(quote["min_yuan"]) - number(fee[1])
                base_high = number(quote["max_yuan"]) - number(fee[1])
                base = str(base_low) if base_low == base_high else f"{base_low}～{base_high}"
                text = f"{prefix}{quote['vehicle']}，车费{base}元，另付高速路桥费约{fee[1]}元，合计预估{amount}元。"
                break
        route_verified = all(checks.get(k) is True for k in ("departure", "destination", "departure_time"))
        if "place_details" in checks:
            route_verified = route_verified and checks["place_details"] is True
        if not route_verified:
            for field, label in (("departure", "上车点"), ("destination", "下车点")):
                if not checks[field] and self._has_progress(field, fields[field]):
                    text += f"已按您的选择点击{label}，报价页未完整显示该地点。"
            text += "这份价格对应当前手机页面，完整行程细节尚未全部核实。"
        if "当前可见" in self.quote_scan.get("reason", ""):
            text += "本次仅比较当前页面可读的服务报价。"
        if within is False:
            text += f"超过您{limit}元的上限；只有您明确接受本次报价才继续。"
        elif within is True:
            text += f"符合您{limit}元以内的要求。"
        if len(self.quote_scan["quotes"]) == 1:
            text += "当前仅核实到一种符合条件的服务，不能保证其他未读选项没有更低价格。"
        if any(not self._eligible_quote(q) for frame in self.quote_scan["observations"] for q in frame["quotes"]):
            text += "本次未擅自采用未授权拼车、会员或额外购买条件价格。"
            conditional = {q["service_key"]: q for frame in self.quote_scan["observations"] for q in frame["quotes"]
                if any(word in q["vehicle"] for word in ("拼车", "顺风车")) and not self._eligible_quote(q)
                and number(q["max_yuan"]) < number(quote["max_yuan"])}
            if conditional:
                other = min(conditional.values(), key=lambda q: number(q["max_yuan"]))
                text += f"还读到{other['vehicle']}预估{other['min_yuan']}～{other['max_yuan']}元，条件不同；若希望改为该服务，请明确说服务名称，先重新确认要求。"
        if overlap:
            text += "其他已读报价：" + "；".join(f"{q['vehicle']}{q['min_yuan']}～{q['max_yuan']}元"
                for q in self.quote_scan["quotes"].values() if q["service_key"] != quote["service_key"]) + "。"
        text = text[:1250] + "您接受这份预估方案吗？不接受可以结束，也可以提出新上限或修改行程。"
        return self.pause_question("quote", "quote", text, quote=quote, checks=checks, observed=fields,
            visible_quotes=quotes, within_budget=within, budget_yuan=limit, route_verified=route_verified)

    def _uses_device_pickup(self):
        place = self.requirement["departure"]
        return place.get("location_type") == "device" or place.get("name") == "当前位置"

    def _keep_app_pickup(self):
        hint = self.requirement.get("place_hints", {}).get("departure", {})
        return (self._uses_device_pickup()
                and not self.requirement.get("place_details", {}).get("departure")
                and not hint.get("detail") and not hint.get("option"))

    def _device_pickup_guidance(self):
        if self._keep_app_pickup():
            return ("起点沿用 App 当前上车点，直接填写目的地；不主动编辑、搜索或另选起点，也不主动询问上车点。"
                    "当前位置不是名为“当前位置”的地点，禁止把这些字输入搜索框。"
                    "若已打开上车点选择页，返回目的地输入；App 必须确认当前上车点才能继续时，保留当前选择并确认。")
        return ("起点表示使用滴滴当前定位，不是名为“当前位置”的地点，禁止把“当前位置”输入地点搜索框。"
                "请返回或打开上车点定位页，读取实际定位的具体位置；需要选择门或接送点时进入上车点确认流程。"
                "定位不明时请用户补充具体上车位置，不要猜测或搜索这个占位名称。")

    def _task_reminder(self):
        parts = []
        for field, label in (("departure", "起点"), ("destination", "终点")):
            place = self.requirement[field]
            text = f"{label}：{place['name']}"
            if place.get("address"):
                text += f"（{place['address']}）"
            detail = self.requirement.get("place_details", {}).get(field, {}).get("name")
            hint = self.requirement.get("place_hints", {}).get(field, {})
            if detail or hint.get("detail"):
                text += f"，本次具体位置：{detail or hint['detail']}"
            parts.append(text)
        if self._uses_device_pickup():
            parts.append(self._device_pickup_guidance())
        parts.append("出发时间：" + self.requirement["departure_time"])
        if self.requirement.get("max_price_yuan") is not None:
            parts.append(f"用户预算上限：{self.requirement['max_price_yuan']}元")
        if self.requirement.get("vehicle"):
            parts.append("车型要求：" + self.requirement["vehicle"])
        progress = self._place_progress_hint()
        return ("本次已确认行程：" + "；".join(parts)
                + ("。" + progress if progress else "")
                + "。只查看报价，不下单。每轮根据当前截图简短判断，只输出一个下一步动作，"
                "等待实际执行后再判断结果；不得自行更换行程或编造其他用户要求。\n")

    def _place_progress_hint(self):
        if self.page_type not in {"home", "form", "quote"}:
            return ""
        observed, pending, missing_departure = fields_from_nodes(self.nodes), [], False
        retained = []
        for field, label in (("departure", "起点"), ("destination", "终点")):
            if field == "departure" and self._keep_app_pickup():
                continue
            current = observed[field]
            if current and self.place_matches(field, current):
                continue
            if self._has_progress(field, current):
                retained.append(f"{label}已点击匹配候选并推进，页面信息不全，不要重复填写。")
                continue
            partial = self._compatible_label(field, current)
            if partial and self.page_type == "quote":
                pending.append(f"报价页未完整显示{label}且缺少本次选点记录，请先展开行程详情核实{label}")
            elif current and not partial and (self.requirement.get("place_hints", {}).get(field, {}).get("detail")
                                             or self.requirement.get("place_details", {}).get(field)):
                pending.append(f"{label}显示“{current[:180]}”，与用户指定位置不符，请仅修正{label}")
            elif current and self._parent_anchor(field, current):
                pending.append(f"{label}已显示相关名称，具体地址和位置仍待核实，不要仅因地址未展开重复填写")
            else:
                missing_departure = missing_departure or field == "departure"
                pending.append(f"{label}尚未落实为“{self.requirement[field]['name']}”，"
                               f"当前页面：{(current or '未读到已选地点')[:180]}")
        if not pending:
            return "".join(retained)
        next_step = ("优先处理尚未落实的起点；若 App 要求先填目的地，可先填写再返回处理起点，不得遗漏"
                     if missing_departure else "继续处理未完成的地点，不要重复填写已匹配的字段")
        return "".join(retained) + "当前填写进度：" + "；".join(pending) + "。" + next_step

    def experience_context(self):
        """Read the current observation and optional window insets without advancing the trip."""
        if (not self.prepared or self.last_app != "滴滴出行"
                or self.page_type not in {"home", "selection", "form"}):
            return None
        selected = fields_from_nodes(self.nodes) if self.page_type != "selection" else {}
        places = {}
        for field in ("departure", "destination"):
            place, detail, hint = self._selection_target(field)
            hint = hint or {}
            specific = (hint.get("option") or detail or {}).get("name") or hint.get("detail")
            places[field] = {
                "name": place["name"], "address": place.get("address"),
                "detail": None if hint.get("use_app_position") else specific,
                "displayed": selected.get(field),
                "progress": self._has_progress(field, selected.get(field)),
            }
            raw = place.get("raw_text")
            if raw and raw != place["name"] and not specific and not hint.get("use_app_position"):
                places[field]["raw_text"] = raw[:80]
        screen = getattr(self, "last_screenshot", None)
        width, height = getattr(screen, "width", 0), getattr(screen, "height", 0)
        editors = [n for n in self.nodes if visible(n) and editable(n)]
        keyboard = None
        if (self.page_type == "selection" and width and height
                and any(n.get("focused") == "true" for n in editors)
                and getattr(self, "_keyboard_reader", None)):
            keyboard = self._keyboard_reader(self.device_id, width, height)
        info = {"keyboard_visible": None if keyboard is None else bool(keyboard),
                "has_occluded_candidates": False, "candidates_truncated": False}

        def visibility(node):
            status = _advice_visibility(node, width, height, keyboard)
            if status in ("partial", "occluded"):
                info["has_occluded_candidates"] = True
            return status

        inputs, candidates = [], []
        for n in editors[:3]:
            state = _advice_visibility(n, width, height, keyboard)
            if state != "occluded":
                inputs.append({"id": f"I{len(inputs)+1}", "visibility": state,
                               "field": field_role(n) or NATIVE_SEARCH_FIELDS.get(resource_id(n)),
                               "text": n["value"][:80], "focused": n.get("focused") == "true"})
        editing = editing_field(self.nodes)
        focused = [i for i in inputs if i["focused"]]
        if len(focused) == 1 and not editing:
            editing = focused[0]["field"]

        def add(index, title, name, address=None, gates=(), source=None):
            state = visibility(title)
            if state == "occluded":
                return
            if len(candidates) >= 6:
                info["candidates_truncated"] = True
                return
            item = {"id": f"C{len(candidates)+1}", "name": name[:80],
                    "source": source or _advice_source(self.nodes, index),
                    "visibility": state, "address": "", "details": []}
            if address:
                address_state = visibility(address)
                if address_state != "occluded":
                    item.update(address=address["value"][:80], address_visibility=address_state)
            for gate in gates:
                gate_state = visibility(gate["node"])
                if gate_state == "occluded":
                    continue
                if len(item["details"]) == 6:
                    info["candidates_truncated"] = True
                    break
                item["details"].append({"label": gate["label"][:32], "visibility": gate_state})
            candidates.append(item)

        if self.page_type == "home":
            for i, n in enumerate(self.nodes):
                value, rid = n["value"], resource_id(n)
                if (not visible(n) or not value or editable(n)
                        or any(word in value for word in BLOCKED_BUTTONS)):
                    continue
                if rid.startswith("ch_oneclick_destination"):
                    add(i, n, value, source="shortcut")
                elif value.startswith(("去：", "去:", "去「")) or "recommend" in rid:
                    add(i, n, value, source="recommendation")
                elif CANDIDATE_ID.search(rid):
                    add(i, n, value)
        if self.page_type == "selection":
            cards = native_poi_cards(self.nodes)
            for card in cards:
                add(card["index"], card["title"], card["name"], card["address"], card["gates"])
            if not cards:
                # Only use a fallback label when its actual node is unambiguous.
                labels = {}
                for i, node in enumerate(self.nodes):
                    if visible(node) and not editable(node) and node["value"]:
                        labels.setdefault(node["value"], []).append(i)
                for option in visible_place_options(self.nodes):
                    names = labels.get(option["name"], [])
                    if len(names) != 1:
                        continue
                    i = names[0]
                    addresses = labels.get(option["address"], [])
                    address = self.nodes[addresses[0]] if len(addresses) == 1 else None
                    add(i, self.nodes[i], option["name"], address)
        return {"page": self.page_type, "editing": editing, "page_info": info,
                "last_field": self.active_field, "keep_pickup": self._keep_app_pickup(),
                "places": places, "inputs": inputs, "candidates": candidates}

    def before_step(self, screenshot, current_app, device_factory=None):
        """Inspect the current page without requiring a fresh trip entry."""
        try:
            self.observe(screenshot, current_app, require_didi=self.prepared,
                         device_factory=device_factory)
            current_app = self.last_app
        except Exception as exc:
            self.nodes = []
            self.write_result("unverified", f"页面读取失败：{exc}")
            raise ValueError(self.report["message"]) from exc
        if self.prepared:
            if self.interactive:
                pause = self._place_pause() if self.assess_places else self._entrance_pause()
                if pause:
                    return pause.message
                if self.confirm_quotes and self._quote_context() is not None and quotes_from_nodes(self.nodes):
                    self.observe(screenshot, current_app, device_factory=device_factory, stable=True)
                    self.verify_finish()
                    if self.report.get("status") in {"needs_user_input", "price_confirmed", "verified"}:
                        return self.report["message"]
                elif not self.searching_cheaper and self._has_verified_budget_conflict():
                    # Ask as soon as the page proves a conflict, without waiting
                    # for a model-generated finish or another arbitrary click.
                    self.observe(screenshot, current_app, device_factory=device_factory, stable=True)
                    if self._has_verified_budget_conflict():
                        return self.verify_finish().message
            return (self._task_reminder() + self.resume_notice + self.quote_scan_hint + f"当前页面：{self.page_type}；当前编辑字段：{self.active_field or '未确定'}。"
                    + self.selection_feedback
                    + "按当前页面继续处理本次起终点和时间；finish 前会独立核对页面。"
                    "历史记录、搜索候选和推荐项均不是已选行程。点击前核对该条目的完整名称与地址，"
                    "优先核对可见的匹配项，未见目标且搜索词不完整时再用本次全名搜索。已点击并推进后，地址折叠或门名省略时不重填；"
                    "实际已选地点明确冲突时仅修正该项，滴滴要求换点时先问用户。"
                    + ("核对本次目的地和时间后查看报价；起点沿用 App 当前上车点，无需为核验主动展开或修改起点。"
                       if self._keep_app_pickup() else
                       "在报价页集中核对行程。缺少选择记录且看不到地点时，先展开详情。")
                    + "不得把旧行程当成本次结果。")
        return (self._task_reminder() + "当前尚未读取到滴滴可见页面，请先打开滴滴出行。"
                "进入后按实际页面继续处理本次行程；完成前仍需核实路线、时间和报价。")

    def before_action(self, action, screenshot, current_app, device_factory, *, user_request=False,
                      confirmed_entrance_field=None):
        proposed = copy.deepcopy(action)
        self._action_id = uuid.uuid4().hex
        previous = self.pending_selection
        self._candidate_tap = None
        decision = (self._model_user_request(action, screenshot, current_app, device_factory)
                    if user_request else self._check_action(action, screenshot, current_app, device_factory,
                                                           confirmed_entrance_field=confirmed_entrance_field))
        if decision.status == "allow" and action.get("action") != "Wait":
            if self.pending_selection and self.pending_selection is not previous and action.get("action") == "Tap":
                self._candidate_tap = self.pending_selection
                self._candidate_tap["element"] = list(action["element"])
                if confirmed_entrance_field:
                    self._candidate_tap["confirmed_entrance"] = True
            elif self.pending_selection is not None:
                # A later Back or unrelated tap cannot validate a stalled tap.
                self.pending_selection, self.selection_feedback = None, ""
            if action.get("action") in {"Type", "Type_Name"}:
                self.selection_progress.pop(self.active_field, None)
                self._confirmed_entrance_fields.discard(self.active_field)
                self.quote_acceptance = None
            elif action.get("action") == "Launch":
                self.selection_progress.clear()
                self._confirmed_entrance_fields.clear()
                self.quote_acceptance = None
        event = {
            "task_id": self.task["task_id"], "at": datetime.now(CN_TZ).isoformat(),
            "action_id": self._action_id, "proposed_action": proposed, "decision": decision.status,
            "message": decision.message, "evidence": self.last_evidence,
            "page_type": self.page_type, "editing_field": self.active_field,
            "pending_selection": self.pending_selection,
        }
        if user_request:
            event["model_user_request"] = True
        if confirmed_entrance_field:
            event["source"] = "confirmed_entrance"
        if action != proposed:
            event["effective_action"] = copy.deepcopy(action)
            event["correction_reason"] = ("按当前首页控件重新定位行程输入入口" if self.page_type == "home"
                                          else "按用户已确认的地点选项重新定位")
        with (self.result_file.parent / "events.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")
        return decision

    def _model_user_request(self, action, screenshot, current_app, device_factory):
        """A native CallUser asks for help, never authorizes a finish or a click."""
        if action.get("action") != "Take_over":
            raise ValueError("用户协助请求必须是 CallUser 转换的接管动作")
        try:
            self.observe(screenshot, current_app, require_didi=self.prepared,
                         device_factory=device_factory, stable=True)
            if self.interactive:
                pause = self._place_pause() if self.assess_places else self._entrance_pause()
                if pause:
                    return pause
                if self.confirm_quotes and self._quote_context() is not None and quotes_from_nodes(self.nodes):
                    return self.verify_finish()
            message = ("模型请求用户协助，但当前页面不足以生成已核验的地点或报价问题；"
                       "已暂停且未执行手机操作：" + action.get("message", ""))
        except Exception as exc:
            message = f"用户协助请求的页面核验失败：{exc}"
        self.write_result("unverified", message)
        return GuardDecision("unverified", message)

    def _home_input_tap(self, action, screenshot):
        """Redirect a native home recommendation to its own field's editor."""
        if self.page_type != "home" or action.get("action") != "Tap":
            return None
        x, y = action["element"][0]*screenshot.width/1000, action["element"][1]*screenshot.height/1000
        marked = candidate_nodes(self.nodes)
        sources = [i for i, n in enumerate(self.nodes) if visible(n) and contains(n, x, y)
                   and resource_id(n).startswith(("home_search_box_", "ch_home_search_"))
                   and CANDIDATE_ID.search(resource_id(n)) and field_role(n) in {"departure", "destination"}]
        # Some versions expose a plain destination label inside the search bar.
        # A label alone must never redirect a tap outside that bar.
        native_recommendation = bool(sources)
        if not native_recommendation:
            expected = normalized(self.requirement["destination"]["name"])
            labels = [i for i, n in enumerate(self.nodes) if visible(n) and contains(n, x, y)
                      and not editable(n) and field_role(n) == "destination"
                      and n["value"].startswith(("去：", "去:", "去「"))]
            if len(labels) != 1 or not expected:
                return None
            label = normalized(self.nodes[labels[0]]["value"][2:].rstrip("」"))
            if not label or "..." in label or expected in label or label in expected:
                return None
            sources = labels
        if len(sources) != 1:
            return None
        source = self.nodes[sources[0]]
        field, root = field_role(source), source["parent"]
        while root is not None:
            n = self.nodes[root]
            if (visible(n) and not marked[root]["_candidate"] and field_role(n) == field
                    and resource_id(n).startswith(("home_search_box_", "ch_home_search_"))):
                break
            root = n["parent"]
        if root is None:
            return (field, None) if native_recommendation else None
        targets = [n for n in descendants(self.nodes, root)
            if field_role(n) == field and resource_id(n).startswith("home_search_box_")
            and resource_id(n).endswith("_address_text") and not CANDIDATE_ID.search(resource_id(n))
            and n.get("enabled", "true") != "false" and bounds_of(n)]
        if len(targets) != 1:
            return field, None
        bounds = bounds_of(targets[0])
        point = [round((bounds[0]+bounds[2])*500/screenshot.width),
                 round((bounds[1]+bounds[3])*500/screenshot.height)]
        tx, ty = point[0]*screenshot.width/1000, point[1]*screenshot.height/1000
        if (not 0 <= tx < screenshot.width or not 0 <= ty < screenshot.height
                or not contains(self.nodes[root], tx, ty)
                or not contains(targets[0], tx, ty)
                or candidate_at(self.nodes, tx, ty, self.page_type) is not None
                or not any(visible(n) and contains(n, tx, ty) and field_role(n) == field
                           and n.get("clickable") == "true" and n.get("enabled", "true") != "false"
                           and not marked[i]["_candidate"]
                           for i, n in enumerate(self.nodes))):
            return field, None
        return field, point

    def _confirmed_native_gate(self, field, screenshot, *, original_row=None):
        """Resolve an exact saved option within a uniquely matched native card and gate."""
        hint = self.requirement.get("place_hints", {}).get(field, {})
        option = hint.get("option")
        if not option or hint.get("use_app_position") or not option.get("address"):
            return None
        parent = self.requirement[field]
        if field == "departure" and parent.get("location_type") == "device":
            parent = {"name": self.device_pickup["value"]} if self.device_pickup else parent
        if original_row is not None and not candidate_matches(parent, original_row):
            return None
        key = (normalized(option["name"]), normalized(option["address"]))
        targets = []
        for card in native_poi_cards(self.nodes):
            if not candidate_matches(parent, native_poi_row(card)):
                continue
            for gate in card["gates"]:
                actual = native_poi_row(card, gate)
                address = card["address"]["value"] if card["address"] is not None else ""
                if (normalized(actual[0]["value"]), normalized(address)) == key:
                    targets.append((card, gate))
        if len(targets) != 1:  # Count actual controls, not deduplicated names/IDs.
            return None
        card, gate = targets[0]
        bounds = bounds_of(gate["node"])
        if not bounds:
            return None
        point = [round((bounds[0]+bounds[2]) * 500 / screenshot.width),
                 round((bounds[1]+bounds[3]) * 500 / screenshot.height)]
        tx, ty = int(point[0] / 1000 * screenshot.width), int(point[1] / 1000 * screenshot.height)
        if (not 0 <= tx < screenshot.width or not 0 <= ty < screenshot.height
                or not contains(card["node"], tx, ty) or not contains(gate["node"], tx, ty)):
            return None
        actual = candidate_at(self.nodes, tx, ty, self.page_type)
        if not actual or not candidate_matches(option, actual):
            return None
        return card, gate, point

    def _confirmed_entrance_point(self, field, screenshot):
        if (self.page_type != "selection" or self.active_field != field
                or pickup_confirmation_page(self.nodes)
                or (self.pending_selection and self.pending_selection["field"] == field)):
            return None
        editors = [n for n in self.nodes if visible(n) and editable(n) and n.get("focused") == "true"]
        if len(editors) != 1:
            return None
        editor = editors[0]
        if (field_role(editor) or NATIVE_SEARCH_FIELDS.get(resource_id(editor))) != field:
            return None
        query = normalized(editor["value"])
        if query in {"", "搜索", "搜索地点", "请输入起点", "请输入终点", *SEARCH_HEADINGS,
                     *(normalized(text) for text in PLACEHOLDERS)}:
            return None
        target = self._confirmed_native_gate(field, screenshot)
        if not target:
            return None
        card, gate, point = target
        if any(node.get("enabled") == "false" for node in (editor, card["node"], gate["node"])):
            return None
        return point

    def take_confirmed_entrance(self, screenshot):
        """Propose at most one direct click per validated user choice."""
        field, self._resumed_entrance_field = self._resumed_entrance_field, None
        point = self._confirmed_entrance_point(field, screenshot) if field else None
        if point:
            return field, {"_metadata": "do", "action": "Tap", "element": point}
        return None

    def _confirmed_place_tap(self, action, screenshot, row):
        """Correct only a same-card Tap to one explicitly chosen native child."""
        field = self.active_field
        if (not self.interactive or action.get("action") != "Tap" or self.page_type != "selection"
                or field not in {"departure", "destination"} or not row
                or (self.pending_selection and self.pending_selection["field"] == field)):
            return None
        target = self._confirmed_native_gate(field, screenshot, original_row=row)
        if not target:
            return None
        card, gate, point = target
        x, y = (action["element"][0] * screenshot.width / 1000,
                action["element"][1] * screenshot.height / 1000)
        if contains(card["node"], x, y) and not contains(gate["node"], x, y):
            return point
        return None

    def _rejected_candidate(self, row):
        """Describe a blocked tap, never infer a wrong POI from a missing hit."""
        field = self.active_field
        label = "起点" if field == "departure" else "终点"
        query = next((n["value"] for n in self.nodes
                      if visible(n) and editable(n) and n.get("focused") == "true"), "")
        observed = "、".join(n["value"] for n in row if n["value"])[:300]
        if not observed:
            feedback = {"type": "target_not_hit", "field": field, "executed": False}
            search = f"；当前搜索内容：{query[:300]}" if query else ""
            return self.retry(f"刚才的点击未执行。落点未读到可靠候选{search}。"
                              f"保留当前搜索内容，重新核对{label}候选的名称和地址所在区域。"
                              + self._task_reminder(), feedback=feedback)

        # A gate label can be appended to the parent title by native_poi_row.
        # Attribute the rejection only to the actual card, never a nearby row.
        names = [n["value"] for n in row if re.search(r"(?:^|_)(?:name|title)$", resource_id(n))]
        addresses = [n["value"] for n in row if re.search(r"(?:^|_)(?:address|addr|subtitle)$", resource_id(n))]
        if len(names) == 1 and resource_id(row[0]) == "content_title":
            names = [card["name"] for card in native_poi_cards(self.nodes)
                     if card["index"] == row[0].get("parent")]
        place, detail, hint = self._selection_target(field)
        feedback = None
        recovery = f"保留已填内容，核对本次{label}的完整名称、地址和指定位置。"
        if field == "departure" and self._uses_device_pickup():
            recovery = self._device_pickup_guidance()
        elif (self.page_type == "selection" and not detail and not hint
              and len(names) == len(addresses) == 1 and names[0] and addresses[0]
              and not re.search(r"…|\.\.\.", names[0] + addresses[0])):
            name = normalized(re.sub(r"确认[上下]车点$", "", names[0]))
            target = normalized(place["name"])
            address, expected = normalized(addresses[0]), normalized(place.get("address"))
            if ((name not in target and target not in name)
                    or (address not in expected and expected not in address)):
                feedback = {"type": "candidate_mismatch", "field": field, "executed": False,
                            "candidate": {"name": names[0], "address": addresses[0]},
                            "query": query, "target": place["name"]}
                recovery = "不要重复选择该项，先核对其余可见候选。"
                if target not in normalized(query):
                    recovery += f"仅当未见目标且输入不完整时，才清空当前{label}搜索框并用本次{label}全名搜索。"
        return self.retry(f"刚才的点击未执行。该候选的名称或地址未匹配本次{label}。"
                          f"当前候选：{observed}。" + self._task_reminder() + recovery, feedback=feedback)

    def _check_action(self, action, screenshot, current_app, device_factory, *, confirmed_entrance_field=None):
        if action["_metadata"] == "finish":
            self.finish_attempts += 1
            try:
                self.observe(screenshot, current_app, device_factory=device_factory, stable=True)
                return self.verify_finish()
            except Exception as exc:
                self.write_result("unverified", f"结束前页面读取失败：{exc}")
                return GuardDecision("unverified", self.report["message"])
        name = action["action"]
        if (name in {"Type", "Type_Name"} and self._uses_device_pickup()
                and normalized(action.get("text")) in {"当前位置", "当前定位", "我的位置", "我的当前位置", "现在的位置"}):
            return self.retry("刚才的占位名称输入未执行。" + self._device_pickup_guidance())
        if name in {"Type", "Type_Name"} and self.active_field == "departure" and self._keep_app_pickup():
            return self.retry(self._device_pickup_guidance())
        if name == "Launch" and action.get("app") != "滴滴出行":
            return self.retry("本任务只允许操作滴滴出行")
        if name in {"Tap", "Double Tap", "Long Press"}:
            try:
                # The model may take seconds to answer; inspect the current button,
                # not only the UI that existed when inference started.
                self.observe(screenshot, current_app, require_didi=self.prepared,
                             device_factory=device_factory)
                if (self.last_screenshot.width, self.last_screenshot.height) != (
                    screenshot.width, screenshot.height
                ):
                    return self.retry("屏幕尺寸发生变化，请根据新截图重新选择操作")
            except Exception as exc:
                self.write_result("unverified", f"点击前无法核实当前页面：{exc}")
                return GuardDecision("unverified", self.report["message"])
            if confirmed_entrance_field and self._confirmed_entrance_point(
                    confirmed_entrance_field, self.last_screenshot) != action["element"]:
                return GuardDecision("retry", "入口控件已变化，刚才未点击，请根据当前页面继续核对已确认入口。")
            # Check the same physical pixel the action handler will tap.
            x = int(action["element"][0] / 1000 * screenshot.width)
            y = int(action["element"][1] / 1000 * screenshot.height)
            hit_nodes = [n for n in self.nodes if visible(n) and contains(n, x, y)]
            hit = [n["value"] for n in hit_nodes]
            if any(word in text for word in BLOCKED_BUTTONS for text in hit):
                self.write_result("unverified", "已阻止下单或支付按钮，报价预览停止")
                return GuardDecision("unverified", self.report["message"])
            if self.page_type == "home" and inside_order_card(
                    self.nodes, x, y, screenshot.width, screenshot.height):
                return self.retry("刚才的点击未执行。该区域包含叫车或支付按钮，请使用正常的行程输入框。")
            change = suggested_stop(self.nodes)
            if change:
                if change == self._declined_stop:
                    return self.retry("用户已另选位置，请使用返回操作修改对应地点")
                pause = self._stop_change_pause(*change)
                if pause:
                    return pause
                if name != "Tap" or not any(resource_id(n) == "confirm_guide_destination" for n in hit_nodes):
                    return self.retry("用户已接受当前替代位置，请仅确认该位置，不要另选地点")
                field, chosen = change
                self.pending_selection = {"field": field, "candidate_text": [chosen]}
                return GuardDecision("allow", "")
            entry = self._home_input_tap(action, screenshot)
            if entry is not None:
                field, point = entry
                if field == "departure" and self._keep_app_pickup():
                    return self.retry(self._device_pickup_guidance())
                if point is None:
                    label = "起点" if field == "departure" else "终点"
                    return self.retry(f"刚才点到首页的{label}推荐项，点击未执行；"
                                      f"请打开同栏的{label}输入入口，不要重复点击推荐地点")
                action["element"] = point
                x, y = int(point[0] / 1000 * screenshot.width), int(point[1] / 1000 * screenshot.height)
                hit_nodes = [n for n in self.nodes if visible(n) and contains(n, x, y)]
                hit = [n["value"] for n in hit_nodes]
                if any(word in text for word in BLOCKED_BUTTONS for text in hit):
                    self.write_result("unverified", "已阻止下单或支付按钮，报价预览停止")
                    return GuardDecision("unverified", self.report["message"])
                if inside_order_card(self.nodes, x, y, screenshot.width, screenshot.height):
                    return self.retry("输入区域与叫车卡片重叠，刚才的点击未执行，请重新检查页面。")
                self.active_field = field
            if pickup_confirmation_page(self.nodes) and any(
                    resource_id(n) == "confirm_guide_destination" for n in hit_nodes):
                if self.interactive and self.assess_places:
                    pause = self._place_pause()
                    if pause:
                        return pause
                current = pickup_current(self.nodes)
                hint = self.requirement.get("place_hints", {}).get("departure", {})
                matched = self.place_matches("departure", current) if hint and not hint.get("use_app_position") else (
                    bool(current) if self._uses_device_pickup()
                    else self._parent_anchor("departure", current))
                if not matched:
                    return self.retry("当前地图上车点尚未匹配用户选择，请先点击用户指定的上车位置，再确认上车点")
                self.pending_selection = {"field": "departure", "candidate_text": [current]}
            if self.prepared:
                row = candidate_at(self.nodes, x, y, self.page_type)
                if row is not None:
                    if not self.active_field:
                        return self.retry("尚未确定正在选择起点还是终点，请先点击明确的行程输入框",
                                          feedback={"type": "field_uncertain", "executed": False})
                    if self.active_field == "departure" and self._keep_app_pickup():
                        return self.retry(self._device_pickup_guidance())
                    detail = self.requirement.get("place_details", {}).get(self.active_field)
                    if self.interactive:
                        pause = self._place_pause() if self.assess_places else self._entrance_pause()
                        if pause:
                            return pause
                    corrected = None if confirmed_entrance_field else self._confirmed_place_tap(action, screenshot, row)
                    if corrected is not None:
                        action["element"] = corrected
                        x = int(corrected[0] / 1000 * screenshot.width)
                        y = int(corrected[1] / 1000 * screenshot.height)
                        if any(word in n["value"] for n in self.nodes if visible(n) and contains(n, x, y)
                               for word in BLOCKED_BUTTONS):
                            self.write_result("unverified", "已阻止下单或支付按钮，报价预览停止")
                            return GuardDecision("unverified", self.report["message"])
                        row = candidate_at(self.nodes, x, y, self.page_type)
                    expected = detail or self.requirement[self.active_field]
                    if self.active_field == "departure" and expected.get("location_type") == "device":
                        expected = {"name": self.device_pickup["value"]} if self.device_pickup else expected
                    hint = self.requirement.get("place_hints", {}).get(self.active_field)
                    if hint and not hint.get("use_app_position"):
                        value = " ".join(n["value"] for n in row)
                        anchored = self._parent_anchor(self.active_field, value)
                        # Bare names are allowed only when the actual focused
                        # search contains this trip's full parent place.
                        anchored = anchored or any(visible(n) and editable(n) and n.get("focused") == "true"
                            and field_role(n) == self.active_field and self._parent_anchor(self.active_field, n["value"])
                            for n in self.nodes)
                        matches = anchored and (candidate_matches(hint["option"], row) if hint.get("option")
                                                else detail_in_text(hint.get("detail"), value))
                    else:
                        matches = candidate_matches(expected, row)
                    if pickup_confirmation_page(self.nodes) and self.active_field == "departure":
                        # This native list exposes full names, but no addresses.
                        # Restrict the exception to this explicit pickup picker.
                        value = " ".join(n["value"] for n in row)
                        if hint and not hint.get("use_app_position"):
                            matches = self.place_matches("departure", value)
                        else:
                            matches = bool(row) and (expected.get("location_type") == "device"
                                                     or self._parent_anchor("departure", value))
                    if not row or not matches:
                        return self._rejected_candidate(row)
                    self.pending_selection = {"field": self.active_field,
                                              "candidate_text": [n["value"] for n in row]}
                    self.selection_feedback = (
                        "上一轮已按用户确认的具体地点修正点击位置，请核对实际已选地点，"
                        "不要把候选点击当成选中成功，也不要连续重复点击。" if corrected is not None else "")
                else:
                    marked = candidate_nodes(self.nodes)
                    roles = {field_role(n) for i, n in enumerate(self.nodes)
                             if n in hit_nodes and not marked[i]["_candidate"]}
                    roles.discard(None)
                    if len(roles) == 1:
                        self.active_field = roles.pop()
                    elif any(any(normalized(p) in normalized(t) for p in PLACEHOLDERS) for t in hit):
                        self.active_field = "destination"
        if confirmed_entrance_field:
            self.selection_feedback = "已发起选门操作，需读取实际已选位置；如仍在搜索页，请检查原因。"
        if self.searching_cheaper and name in {"Tap", "Swipe", "Back"}:
            self.search_actions += 1
        self._record_quote_scan_action(action, screenshot)
        return GuardDecision("allow", "")

    def pause_question(self, kind, field, text, options=None, search_exhausted=False, **details):
        question = {"id": uuid.uuid4().hex, "kind": kind, "field": field, "text": text,
                    "options": options or [], "search_exhausted": search_exhausted}
        if kind == "place_detail":
            question.update(mode=details.pop("mode"), current_place=details.pop("current_place", None))
        if kind == "quote":
            question.update(quote=copy.deepcopy(details["quote"]), budget_yuan=details.pop("budget_yuan"),
                            within_budget=details["within_budget"], route_verified=details["route_verified"])
        self.write_result("needs_user_input", text, question=question, **details)
        return GuardDecision("needs_user_input", text)

    def retry(self, message, *, feedback=None, **details):
        self.rejections += 1
        if self.finish_attempts >= 3 or self.rejections >= 6:
            self.write_result("unverified", message, **details)
            return GuardDecision("unverified", message)
        self.write_result("unverified", message, **details)
        return GuardDecision("retry", "页面核验未通过：" + message.rstrip("。") + "。请根据本次需求修正或展开详情。",
                             feedback=feedback)

    def verify_finish(self):
        pause = self._place_pause()
        if pause:
            return pause
        fields = fields_from_nodes(self.nodes)
        texts = [n["value"] for n in selected_nodes(self.nodes) if visible(n)]
        for text in texts:
            if any(s in text for s in ("暂不支持预约", "不支持预约", "无法获取报价", "下单后查看价格")):
                self.write_result("unavailable", "页面明确无法预览报价：" + text)
                return GuardDecision("unavailable", self.report["message"])
        expected_time = time_key(self.requirement["departure_time"], self.created_at)
        observed_time = time_key(fields["departure_time"], datetime.now(CN_TZ)) if fields["departure_time"] else None
        checks = {
            "quote_page": self.page_type == "quote",
            "departure": self.place_matches("departure", fields["departure"]),
            "destination": self.place_matches("destination", fields["destination"]),
            "departure_time": expected_time is not None and expected_time == observed_time,
        }
        if self.assess_places:
            checks["place_details"] = all(
                self.place_assessments.get(f, {}).get("decision", {}).get("need_clarification") is False
                for f in ("departure", "destination"))
        quotes = quotes_from_nodes(self.nodes, self.requirement.get("vehicle"))
        checks["quote"] = bool(quotes)
        route_verified = all(checks.values())
        if not route_verified and not (self.confirm_quotes and self._quote_context() is not None
                                      and checks["quote"]):
            labels = {"quote_page": "实际报价页面", "departure": "起点", "destination": "终点",
                      "departure_time": "出发时间", "quote": "可读报价", "place_details": "具体上下车位置判断"}
            missing = "、".join(labels[k] for k, ok in checks.items() if not ok)
            return self.retry(f"本次行程的 {missing} 尚未匹配页面证据",
                              checks=checks, observed=fields)
        if self.confirm_quotes:
            quotes, quote = self._review_quotes()
            checks["quote_comparison"] = self.quote_scan["complete"] and quote is not None and quote in quotes
            if not checks["quote_comparison"] or self.quote_scan_hint:
                message = self.quote_scan_hint or "没有核实到符合当前条件的可用报价，请检查实际服务条件；不能编造价格。"
                if self.finish_attempts >= 3:
                    return self.retry(message, checks=checks, observed=fields)
                self.write_result("unverified", message, checks=checks, observed=fields)
                return GuardDecision("retry", message)
            checks["quote_accepted"] = self._accepted_current_quote(quote)
            if not checks["quote_accepted"]:
                return self._quote_pause(quote, checks, fields, quotes)
        else:
            quote = min(quotes, key=lambda q: number(q["max_yuan"]))
        limit = self.requirement.get("max_price_yuan")
        within_budget = number(quote["max_yuan"]) <= number(limit) if limit is not None else None
        amount = quote["min_yuan"] if quote["min_yuan"] == quote["max_yuan"] else quote["min_yuan"] + "–" + quote["max_yuan"]
        if self.confirm_quotes and not route_verified:
            message = (f"您已接受当前页面{quote['vehicle']}的预估方案，合计预估{amount}元。"
                       "金额确认已完成；完整行程细节尚未全部核实，未叫车。")
            self.write_result("price_confirmed", message, checks=checks, observed=fields,
                quote=quote, visible_quotes=quotes, within_budget=within_budget,
                route_verified=False, quote_accepted=True)
            return GuardDecision("price_confirmed", message)
        if self.interactive and not self.confirm_quotes and within_budget is False:
            if self.searching_cheaper and self.search_actions == 0:
                return self.retry("请先检查其他实际可选报价；不要把同一报价直接再次提交为完成")
            exhausted = self.searching_cheaper or len(self.budget_history) >= 2
            text = f"本次路线当前可见的较低预估费用为{amount}元，超过您{limit}元的预算。"
            text += ("当前检查仍未发现预算内报价，您希望调整预算，还是保持预算结束查询？" if exhausted
                     else "您希望保持预算继续查看其他报价，还是调整预算？也可以结束查询。")
            return self.pause_question("budget", "max_price_yuan", text, search_exhausted=exhausted,
                checks=checks, observed=fields, quote=quote, visible_quotes=quotes,
                within_budget=False, device_pickup=self.device_pickup)
        message = f"本次起终点和时间匹配；{quote['vehicle']}可见预估费用 {amount} 元"
        if within_budget is not None:
            message += "，预算内" if within_budget else ("，超过原预算，用户已明确接受本次报价" if self.confirm_quotes else "，超过预算，不叫车")
        if self.confirm_quotes:
            message += "。您已接受本次预估方案；报价预览完成，尚未叫车。"
        self.write_result("verified", message, checks=checks, observed=fields,
                          quote=quote, visible_quotes=quotes, within_budget=within_budget,
                          route_verified=True,
                          **({"quote_accepted": True} if self.confirm_quotes else {}),
                          device_pickup=self.device_pickup)
        return GuardDecision("verified", message)
