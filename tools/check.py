"""静态检查：只读校验清单与代码，不导入插件、不发起任何网络调用。

    python tools/check.py

检查项：
1. plugin.json 是合法 JSON，字段符合 TgtoDrive 插件协议的限制。
2. plugin.py 能通过 py_compile（不执行模块）。
3. plugin.py 暴露了清单声明所需的入口函数。
4. 清单声明的 inputs 与 ui.field 引用的名称一一对应。
"""

import json
import py_compile
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
INPUT_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
INPUT_TYPES = {
    "text", "textarea", "password", "email", "url", "tel", "search", "date",
    "datetime-local", "time", "color", "number", "range", "boolean", "switch",
    "select", "radio", "multiselect",
}
UI_TYPES = {
    "field", "group", "card", "grid", "tabs", "heading", "text", "code",
    "badge", "alert", "markdown", "divider", "image", "link", "table",
    "progress", "button",
}

errors = []
warnings = []


def check(cond, message):
    if not cond:
        errors.append(message)


def walk_ui(components, depth=1):
    for comp in components or []:
        if not isinstance(comp, dict):
            errors.append("ui 组件不是对象：%r" % (comp,))
            continue
        ctype = comp.get("type")
        check(ctype in UI_TYPES, "未知的 ui 组件类型：%r" % ctype)
        if ctype == "field":
            yield comp.get("name")
        children = comp.get("children")
        if isinstance(children, list):
            check(depth < 8, "ui 嵌套超过 8 层")
            for name in walk_ui(children, depth + 1):
                yield name
        if ctype == "button":
            check(comp.get("action") in ("run", "save", "reset"),
                  "button.action 只能是 run / save / reset：%r" % comp.get("action"))


def main():
    manifest_path = ROOT / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    check(manifest.get("schema_version") == 1, "schema_version 必须是 1")
    check(bool(ID_RE.match(str(manifest.get("id") or ""))),
          "插件 id 不合法：%r" % manifest.get("id"))
    for key in ("name", "version"):
        check(isinstance(manifest.get(key), str) and manifest[key],
              "%s 必须是非空字符串" % key)
    check(re.match(r"^\d+(\.\d+)*([abrc]+)?$", str(manifest.get("version") or "")),
          "version 建议符合 PEP 440：%r" % manifest.get("version"))
    timeout = manifest.get("timeout")
    check(isinstance(timeout, int) and timeout >= 0, "timeout 必须是非负整数")
    entry = manifest.get("entry") or "plugin.py"
    check((ROOT / entry).is_file(), "入口文件不存在：%s" % entry)

    inputs = manifest.get("inputs") or []
    check(len(inputs) <= 50, "inputs 超过 50 个")
    names = []
    for item in inputs:
        name = item.get("name")
        check(bool(INPUT_NAME_RE.match(str(name or ""))),
              "输入 name 不合法：%r" % name)
        check(name not in names, "输入 name 重复：%s" % name)
        names.append(name)
        check(item.get("type") in INPUT_TYPES,
              "输入 %s 的类型不支持：%r" % (name, item.get("type")))
        if item.get("type") in ("select", "radio", "multiselect"):
            options = item.get("options") or []
            check(1 <= len(options) <= 100, "输入 %s 的选项数要在 1–100" % name)
            values = [opt.get("value") for opt in options]
            check(len(set(values)) == len(values),
                  "输入 %s 的选项 value 必须唯一" % name)
            check(all(isinstance(v, str) for v in values),
                  "输入 %s 的选项 value 必须是字符串" % name)
    required = [item["name"] for item in inputs if item.get("required")]
    check("api_key" in required, "api_key 应当是必填项")

    ui = manifest.get("ui") or {}
    components = ui.get("components") or []
    total = [0]

    def count(comps):
        for comp in comps or []:
            total[0] += 1
            if isinstance(comp, dict) and isinstance(comp.get("children"), list):
                count(comp["children"])

    count(components)
    check(total[0] <= 200, "ui 组件超过 200 个（当前 %d）" % total[0])
    referenced = list(walk_ui(components))
    for name in referenced:
        check(name in names, "ui 引用了未声明的输入：%r" % name)
    check(len(referenced) == len(set(referenced)),
          "ui 重复引用了同一个输入")
    missing = [n for n in names if n not in referenced]
    if missing:
        warnings.append("这些输入没有出现在 ui 里（会自动追加到表单）：%s"
                        % ", ".join(missing))

    sources = manifest.get("media_sources") or []
    check(1 <= len(sources) <= 16, "media_sources 要声明 1–16 个站点")
    source_ids = []
    for src in sources:
        sid = src.get("id")
        check(bool(SOURCE_ID_RE.match(str(sid or ""))),
              "站点 id 不合法：%r" % sid)
        check(sid not in source_ids, "站点 id 重复：%s" % sid)
        source_ids.append(sid)
        label = src.get("label")
        check(isinstance(label, str) and 1 <= len(label) <= 32,
              "站点 label 必须是 1–32 字符：%r" % label)
        patterns = src.get("message_patterns") or []
        check(len(patterns) <= 16, "message_patterns 最多 16 条")
        for pattern in patterns:
            check("://" not in pattern and "*" not in pattern[:-1],
                  "message_patterns 只能写域名或域名加路径，且 * 只能在末尾：%s"
                  % pattern)

    # 只编译，不导入
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "plugin.pyc"
        try:
            py_compile.compile(str(ROOT / entry), cfile=str(target), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append("plugin.py 编译失败：%s" % exc)

    source = (ROOT / entry).read_text(encoding="utf-8")
    needed = ["def run(params, context)"]
    if any(src.get("resolve") for src in sources):
        needed.append("def resolve_resource(item, action, context)")
    if any(src.get("message_patterns") for src in sources):
        needed.append("def handle_message(message, context)")
    if sources:
        needed.append("def search_resources(query, params, context)")
    for signature in needed:
        check(signature in source, "入口文件缺少：%s" % signature)

    for message in warnings:
        print("提示: %s" % message)
    if errors:
        for message in errors:
            print("错误: %s" % message)
        print("检查未通过，共 %d 项。" % len(errors))
        return 1
    print("检查通过：清单 %d 个输入、%d 个 ui 组件、%d 个站点；入口编译正常。"
          % (len(inputs), total[0], len(sources)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
